use std::io::BufRead;
use std::sync::Arc;

use rustls::client::danger::{HandshakeSignatureValid, ServerCertVerified, ServerCertVerifier};
use rustls::client::{verify_server_cert_signed_by_trust_anchor, WebPkiServerVerifier};
use rustls::crypto::{CryptoProvider, WebPkiSupportedAlgorithms};
use rustls::pki_types::{CertificateDer, ServerName, UnixTime};
use rustls::server::ParsedCertificate;
use rustls::{ClientConfig, DigitallySignedStruct, RootCertStore, SignatureScheme};

/// How the database server's certificate is checked (`DB_TLS_VERIFY`).
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum TlsVerify {
    /// The certificate chains to a CA in `CERT_FILE` and names the host. The
    /// default.
    Full,
    /// The certificate chains to a CA in `CERT_FILE`; its names are not
    /// checked. Only for a CA that issues certificates for this one server,
    /// where the chain alone identifies it.
    Ca,
}

/// Unset or empty is `full`; any value other than `full` or `ca` is an error.
pub fn tls_verify_mode(value: Option<&str>) -> Result<TlsVerify, String> {
    match value.map(str::trim) {
        None | Some("") | Some("full") => Ok(TlsVerify::Full),
        Some("ca") => Ok(TlsVerify::Ca),
        Some(other) => Err(format!(
            "DB_TLS_VERIFY must be \"full\" or \"ca\"; got \"{other}\""
        )),
    }
}

/// The CA certificates in a PEM file.
pub fn root_store(pem: &mut dyn BufRead) -> Result<RootCertStore, String> {
    let mut roots = RootCertStore::empty();
    for cert in rustls_pemfile::certs(pem) {
        let cert = cert.map_err(|err| format!("CERT_FILE is not valid PEM: {err}"))?;
        roots
            .add(cert)
            .map_err(|err| format!("CERT_FILE holds an unusable CA certificate: {err}"))?;
    }
    Ok(roots)
}

pub fn client_config(roots: RootCertStore, mode: TlsVerify) -> Result<ClientConfig, String> {
    match mode {
        TlsVerify::Full => Ok(ClientConfig::builder()
            .with_root_certificates(roots)
            .with_no_client_auth()),
        TlsVerify::Ca => {
            let provider = Arc::new(rustls::crypto::aws_lc_rs::default_provider());
            let verifier = CaOnlyVerifier::new(roots, provider.clone())?;
            Ok(ClientConfig::builder_with_provider(provider)
                .with_safe_default_protocol_versions()
                .map_err(|err| err.to_string())?
                .dangerous()
                .with_custom_certificate_verifier(Arc::new(verifier))
                .with_no_client_auth())
        }
    }
}

/// Checks the chain as `WebPkiServerVerifier` does (trust anchor,
/// signatures, validity period, server-auth usage) but not the names. The
/// handshake signatures are checked by the WebPKI verifier itself.
#[derive(Debug)]
struct CaOnlyVerifier {
    roots: Arc<RootCertStore>,
    algorithms: WebPkiSupportedAlgorithms,
    webpki: Arc<WebPkiServerVerifier>,
}

impl CaOnlyVerifier {
    fn new(roots: RootCertStore, provider: Arc<CryptoProvider>) -> Result<Self, String> {
        let roots = Arc::new(roots);
        let webpki = WebPkiServerVerifier::builder_with_provider(roots.clone(), provider.clone())
            .build()
            .map_err(|err| format!("CERT_FILE cannot verify the server: {err}"))?;
        Ok(Self {
            roots,
            algorithms: provider.signature_verification_algorithms,
            webpki,
        })
    }
}

impl ServerCertVerifier for CaOnlyVerifier {
    fn verify_server_cert(
        &self,
        end_entity: &CertificateDer<'_>,
        intermediates: &[CertificateDer<'_>],
        _server_name: &ServerName<'_>,
        _ocsp_response: &[u8],
        now: UnixTime,
    ) -> Result<ServerCertVerified, rustls::Error> {
        let cert = ParsedCertificate::try_from(end_entity)?;
        verify_server_cert_signed_by_trust_anchor(
            &cert,
            &self.roots,
            intermediates,
            now,
            self.algorithms.all,
        )?;
        Ok(ServerCertVerified::assertion())
    }

    fn verify_tls12_signature(
        &self,
        message: &[u8],
        cert: &CertificateDer<'_>,
        dss: &DigitallySignedStruct,
    ) -> Result<HandshakeSignatureValid, rustls::Error> {
        self.webpki.verify_tls12_signature(message, cert, dss)
    }

    fn verify_tls13_signature(
        &self,
        message: &[u8],
        cert: &CertificateDer<'_>,
        dss: &DigitallySignedStruct,
    ) -> Result<HandshakeSignatureValid, rustls::Error> {
        self.webpki.verify_tls13_signature(message, cert, dss)
    }

    fn supported_verify_schemes(&self) -> Vec<SignatureScheme> {
        self.webpki.supported_verify_schemes()
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use rustls::{CertificateError, Error};
    use std::time::Duration;

    // testdata/tls/gen.sh makes these.
    const CA: &[u8] = include_bytes!("testdata/tls/ca.pem");
    const OTHER_CA: &[u8] = include_bytes!("testdata/tls/other-ca.pem");
    const NAMED: &[u8] = include_bytes!("testdata/tls/named.pem");
    const TRAILING_DOT: &[u8] = include_bytes!("testdata/tls/trailing-dot.pem");
    const OTHER_CA_SIGNED: &[u8] = include_bytes!("testdata/tls/other-ca-signed.pem");

    const HOST: &str = "db.example.internal";

    fn roots(pem: &[u8]) -> RootCertStore {
        root_store(&mut &pem[..]).unwrap()
    }

    fn cert(pem: &[u8]) -> CertificateDer<'static> {
        rustls_pemfile::certs(&mut &pem[..])
            .next()
            .unwrap()
            .unwrap()
    }

    fn provider() -> Arc<CryptoProvider> {
        Arc::new(rustls::crypto::aws_lc_rs::default_provider())
    }

    fn full(pem: &[u8], host: &str, now: UnixTime) -> Result<ServerCertVerified, Error> {
        let verifier = WebPkiServerVerifier::builder_with_provider(Arc::new(roots(CA)), provider())
            .build()
            .unwrap();
        verifier.verify_server_cert(&cert(pem), &[], &server_name(host), &[], now)
    }

    fn ca_only(pem: &[u8], host: &str, now: UnixTime) -> Result<ServerCertVerified, Error> {
        let verifier = CaOnlyVerifier::new(roots(CA), provider()).unwrap();
        verifier.verify_server_cert(&cert(pem), &[], &server_name(host), &[], now)
    }

    fn server_name(host: &str) -> ServerName<'static> {
        ServerName::try_from(host.to_string()).unwrap()
    }

    fn at_year(year: u64) -> UnixTime {
        UnixTime::since_unix_epoch(Duration::from_secs((year - 1970) * 365 * 24 * 3600))
    }

    fn invalid(result: Result<ServerCertVerified, Error>) -> CertificateError {
        match result {
            Err(Error::InvalidCertificate(err)) => err,
            other => panic!("expected an invalid certificate, got {other:?}"),
        }
    }

    #[test]
    fn mode_defaults_to_full_and_rejects_unknown_values() {
        assert_eq!(tls_verify_mode(None), Ok(TlsVerify::Full));
        assert_eq!(tls_verify_mode(Some("")), Ok(TlsVerify::Full));
        assert_eq!(tls_verify_mode(Some("full")), Ok(TlsVerify::Full));
        assert_eq!(tls_verify_mode(Some("ca")), Ok(TlsVerify::Ca));
        for bad in ["CA", "verify-ca", "none", "true"] {
            let err = tls_verify_mode(Some(bad)).unwrap_err();
            assert!(err.starts_with("DB_TLS_VERIFY must be"), "{err}");
        }
    }

    #[test]
    fn full_mode_needs_the_name() {
        let now = UnixTime::now();
        assert!(full(NAMED, HOST, now).is_ok());
        assert!(matches!(
            invalid(full(NAMED, "other.example", now)),
            CertificateError::NotValidForName
        ));
        // A name with a trailing dot in the certificate matches no host.
        assert!(matches!(
            invalid(full(TRAILING_DOT, HOST, now)),
            CertificateError::NotValidForName
        ));
    }

    #[test]
    fn ca_mode_accepts_any_name_from_the_ca() {
        let now = UnixTime::now();
        assert!(ca_only(TRAILING_DOT, HOST, now).is_ok());
        assert!(ca_only(NAMED, "other.example", now).is_ok());
        assert!(ca_only(NAMED, "192.0.2.9", now).is_ok());
    }

    #[test]
    fn ca_mode_refuses_another_ca() {
        assert!(matches!(
            invalid(ca_only(OTHER_CA_SIGNED, HOST, UnixTime::now())),
            CertificateError::UnknownIssuer
        ));
        // The same certificate is fine against the CA that signed it.
        let verifier = CaOnlyVerifier::new(roots(OTHER_CA), provider()).unwrap();
        let result = verifier.verify_server_cert(
            &cert(OTHER_CA_SIGNED),
            &[],
            &server_name(HOST),
            &[],
            UnixTime::now(),
        );
        assert!(result.is_ok());
    }

    #[test]
    fn ca_mode_refuses_a_certificate_outside_its_validity_period() {
        assert!(matches!(
            invalid(ca_only(TRAILING_DOT, HOST, at_year(2200))),
            CertificateError::Expired
        ));
        assert!(matches!(
            invalid(ca_only(TRAILING_DOT, HOST, at_year(2000))),
            CertificateError::NotValidYet
        ));
    }

    #[test]
    fn ca_mode_checks_handshake_signatures_with_the_webpki_verifier() {
        let verifier = CaOnlyVerifier::new(roots(CA), provider()).unwrap();
        assert!(!verifier.supported_verify_schemes().is_empty());
        assert_eq!(
            verifier.supported_verify_schemes(),
            verifier.webpki.supported_verify_schemes()
        );
    }

    #[test]
    fn client_config_builds_in_both_modes_and_ca_mode_needs_a_ca() {
        assert!(client_config(roots(CA), TlsVerify::Full).is_ok());
        assert!(client_config(roots(CA), TlsVerify::Ca).is_ok());
        assert!(client_config(RootCertStore::empty(), TlsVerify::Ca).is_err());
    }
}

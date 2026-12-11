use std::str::FromStr;

use tokio_postgres::Config;

/// The database connection settings: `DATABASE_URL` when it is set and not
/// empty, otherwise `DB_USER`, `DB_PASSWORD`, `DB_NAME`, `DB_HOST` and
/// `DB_PORT`. With `DATABASE_URL`, a non-empty `DB_HOST` replaces the URL's
/// host, both to connect to and as the name TLS verifies; everything else
/// comes from the URL. TLS is not decided here: `CERT_FILE` chooses the
/// connector.
///
/// `var` looks up an environment variable, so tests need not change the
/// process environment. Errors never contain the URL or the password.
pub fn connection_config(var: impl Fn(&str) -> Option<String>) -> Result<Config, String> {
    let non_empty = |name: &str| var(name).filter(|value| !value.trim().is_empty());
    match non_empty("DATABASE_URL") {
        Some(url) => match non_empty("DB_HOST") {
            Some(host) => config_from_url_with_host(url.trim(), host.trim()),
            None => config_from_url(url.trim()),
        },
        None => config_from_parts(&var),
    }
}

fn config_from_url(url: &str) -> Result<Config, String> {
    // tokio-postgres also accepts "key=value" strings, whose parse errors can
    // quote characters of the value; only URLs are accepted here.
    if !(url.starts_with("postgres://") || url.starts_with("postgresql://")) {
        return Err("DATABASE_URL must be a postgres:// or postgresql:// URL".to_string());
    }
    Config::from_str(url)
        .map_err(|err| format!("DATABASE_URL is not a valid connection URL: {err}"))
}

fn config_from_url_with_host(url: &str, host: &str) -> Result<Config, String> {
    let parsed = config_from_url(url)?;
    if parsed.get_hosts().len() > 1 || !parsed.get_hostaddrs().is_empty() {
        return Err(
            "DB_HOST can replace the DATABASE_URL host only when the URL names one host and no hostaddr"
                .to_string(),
        );
    }
    // tokio-postgres can add a host but not replace one, so the URL is parsed
    // again without its host.
    let mut config = config_from_url(&without_host(url))?;
    if config.get_ports().is_empty() {
        config.port(parsed.get_ports().first().copied().unwrap_or(5432));
    }
    config.host(host);
    Ok(config)
}

/// The URL with its host and port removed, split the way tokio-postgres
/// splits it: the credentials end at the first `@`, the host at the next `/`
/// or `?`.
fn without_host(url: &str) -> String {
    let prefix_len = url.find("://").map_or(0, |i| i + 3);
    let (prefix, rest) = url.split_at(prefix_len);
    let host_start = rest.find('@').map_or(0, |i| i + 1);
    let host_end = rest[host_start..]
        .find(&['/', '?'][..])
        .map_or(rest.len(), |i| host_start + i);
    format!("{prefix}{}{}", &rest[..host_start], &rest[host_end..])
}

fn config_from_parts(var: &impl Fn(&str) -> Option<String>) -> Result<Config, String> {
    let required = |name: &str| {
        var(name).ok_or_else(|| format!("Required environment variable \"{name}\" not set"))
    };
    let port = required("DB_PORT")?
        .parse::<u16>()
        .map_err(|_| "DB_PORT must be a port number".to_string())?;

    let mut config = Config::new();
    config
        .user(&required("DB_USER")?)
        .password(required("DB_PASSWORD")?)
        .dbname(&required("DB_NAME")?)
        .host(&required("DB_HOST")?)
        .port(port);
    Ok(config)
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::collections::HashMap;
    use tokio_postgres::config::{Host, SslMode};

    const PASSWORD: &str = "s3cretPassw0rd";

    fn env(pairs: &[(&str, &str)]) -> impl Fn(&str) -> Option<String> {
        let map: HashMap<String, String> = pairs
            .iter()
            .map(|(k, v)| (k.to_string(), v.to_string()))
            .collect();
        move |name| map.get(name).cloned()
    }

    fn db_parts() -> Vec<(&'static str, &'static str)> {
        vec![
            ("DB_USER", "indexer"),
            ("DB_PASSWORD", PASSWORD),
            ("DB_NAME", "passport_scorer"),
            ("DB_HOST", "parts.example.internal"),
            ("DB_PORT", "5433"),
        ]
    }

    fn url() -> String {
        format!("postgres://scorer:{PASSWORD}@db.example.internal:5432/scorer?sslmode=require")
    }

    #[test]
    fn database_url_sets_every_field() {
        let config = connection_config(env(&[("DATABASE_URL", &url())])).unwrap();
        assert_eq!(config.get_user(), Some("scorer"));
        assert_eq!(config.get_password(), Some(PASSWORD.as_bytes()));
        assert_eq!(config.get_dbname(), Some("scorer"));
        assert_eq!(
            config.get_hosts(),
            &[Host::Tcp("db.example.internal".to_string())]
        );
        assert_eq!(config.get_ports(), &[5432]);
        assert_eq!(config.get_ssl_mode(), SslMode::Require);
    }

    #[test]
    fn postgresql_scheme_is_accepted() {
        let url = format!("postgresql://scorer:{PASSWORD}@db.example.internal:5432/scorer");
        let config = connection_config(env(&[("DATABASE_URL", &url)])).unwrap();
        assert_eq!(config.get_user(), Some("scorer"));
        // No sslmode in the URL leaves the default, as the DB_* settings do.
        assert_eq!(config.get_ssl_mode(), SslMode::Prefer);
    }

    #[test]
    fn database_url_password_is_percent_decoded() {
        let url = "postgres://scorer:p%40ss%3Aw%2Frd@db.example.internal:5432/scorer";
        let config = connection_config(env(&[("DATABASE_URL", url)])).unwrap();
        assert_eq!(config.get_password(), Some("p@ss:w/rd".as_bytes()));
    }

    #[test]
    fn database_url_wins_over_db_parts_except_db_host() {
        let url = url();
        let mut pairs = db_parts();
        pairs.push(("DATABASE_URL", &url));
        let config = connection_config(env(&pairs)).unwrap();
        assert_eq!(config.get_user(), Some("scorer"));
        assert_eq!(config.get_password(), Some(PASSWORD.as_bytes()));
        assert_eq!(config.get_dbname(), Some("scorer"));
        assert_eq!(
            config.get_hosts(),
            &[Host::Tcp("parts.example.internal".to_string())]
        );
        assert_eq!(config.get_ports(), &[5432]);
        assert_eq!(config.get_ssl_mode(), SslMode::Require);
    }

    #[test]
    fn db_host_replaces_only_the_url_host() {
        let url = format!(
            "postgresql://scorer:{PASSWORD}@192.0.2.9:6543/scorer?sslmode=require&application_name=indexer"
        );
        let config = connection_config(env(&[
            ("DATABASE_URL", &url),
            ("DB_HOST", "db.example.internal"),
        ]))
        .unwrap();
        assert_eq!(
            config.get_hosts(),
            &[Host::Tcp("db.example.internal".to_string())]
        );
        assert!(config.get_hostaddrs().is_empty());
        assert_eq!(config.get_ports(), &[6543]);
        assert_eq!(config.get_user(), Some("scorer"));
        assert_eq!(config.get_password(), Some(PASSWORD.as_bytes()));
        assert_eq!(config.get_dbname(), Some("scorer"));
        assert_eq!(config.get_ssl_mode(), SslMode::Require);
        assert_eq!(config.get_application_name(), Some("indexer"));
    }

    #[test]
    fn db_host_keeps_the_default_port_and_fills_a_url_without_a_host() {
        for url in [
            format!("postgres://scorer:{PASSWORD}@192.0.2.9/scorer"),
            format!("postgres://scorer:{PASSWORD}@/scorer"),
            format!("postgres://scorer:{PASSWORD}@:5432/scorer"),
        ] {
            let config = connection_config(env(&[
                ("DATABASE_URL", &url),
                ("DB_HOST", "db.example.internal"),
            ]))
            .unwrap();
            assert_eq!(
                config.get_hosts(),
                &[Host::Tcp("db.example.internal".to_string())],
                "{url}"
            );
            assert_eq!(config.get_ports(), &[5432], "{url}");
            assert_eq!(config.get_dbname(), Some("scorer"), "{url}");
        }
    }

    #[test]
    fn empty_db_host_leaves_the_url_host() {
        let config = connection_config(env(&[("DATABASE_URL", &url()), ("DB_HOST", " ")])).unwrap();
        assert_eq!(
            config.get_hosts(),
            &[Host::Tcp("db.example.internal".to_string())]
        );
    }

    #[test]
    fn db_host_is_refused_for_a_multi_host_url_without_echoing_it() {
        for url in [
            format!("postgres://scorer:{PASSWORD}@a.example:5432,b.example:5432/scorer"),
            format!("postgres://scorer:{PASSWORD}@a.example/scorer?hostaddr=192.0.2.9"),
        ] {
            let err = connection_config(env(&[
                ("DATABASE_URL", &url),
                ("DB_HOST", "db.example.internal"),
            ]))
            .unwrap_err();
            assert!(err.starts_with("DB_HOST can replace"), "{err}");
            assert!(!err.contains(PASSWORD), "{err}");
        }
    }

    #[test]
    fn without_host_matches_the_url_grammar() {
        assert_eq!(
            without_host("postgres://u:p@h:1/db?sslmode=require"),
            "postgres://u:p@/db?sslmode=require"
        );
        assert_eq!(without_host("postgresql://h:1?x=y"), "postgresql://?x=y");
        assert_eq!(without_host("postgres://u@[::1]:5432"), "postgres://u@");
    }

    #[test]
    fn db_parts_are_used_without_database_url() {
        let config = connection_config(env(&db_parts())).unwrap();
        assert_eq!(config.get_user(), Some("indexer"));
        assert_eq!(config.get_password(), Some(PASSWORD.as_bytes()));
        assert_eq!(config.get_dbname(), Some("passport_scorer"));
        assert_eq!(
            config.get_hosts(),
            &[Host::Tcp("parts.example.internal".to_string())]
        );
        assert_eq!(config.get_ports(), &[5433]);
        assert_eq!(config.get_ssl_mode(), SslMode::Prefer);
    }

    #[test]
    fn empty_database_url_falls_back_to_db_parts() {
        let mut pairs = db_parts();
        pairs.push(("DATABASE_URL", "  "));
        let config = connection_config(env(&pairs)).unwrap();
        assert_eq!(config.get_user(), Some("indexer"));
    }

    #[test]
    fn missing_db_part_is_named() {
        let pairs: Vec<_> = db_parts()
            .into_iter()
            .filter(|(name, _)| *name != "DB_HOST")
            .collect();
        let err = connection_config(env(&pairs)).unwrap_err();
        assert_eq!(err, "Required environment variable \"DB_HOST\" not set");
    }

    #[test]
    fn debug_output_omits_the_password() {
        for config in [
            connection_config(env(&[("DATABASE_URL", &url())])).unwrap(),
            connection_config(env(&[("DATABASE_URL", &url()), ("DB_HOST", "h.example")])).unwrap(),
            connection_config(env(&db_parts())).unwrap(),
        ] {
            assert!(!format!("{config:?}").contains(PASSWORD));
        }
    }

    #[test]
    fn errors_never_contain_the_password() {
        let bad = [
            // Not a URL: a key=value string.
            format!("host=db.example.internal password={PASSWORD} user=scorer"),
            // An option tokio-postgres does not know.
            format!("postgres://scorer:{PASSWORD}@db.example.internal:5432/scorer?sslrootcert=x"),
            // An sslmode it does not support.
            format!(
                "postgres://scorer:{PASSWORD}@db.example.internal:5432/scorer?sslmode=verify-full"
            ),
            // A port that is not a number.
            format!("postgres://scorer:{PASSWORD}@db.example.internal:port/scorer"),
        ];
        for url in bad {
            let err = connection_config(env(&[("DATABASE_URL", &url)])).unwrap_err();
            assert!(err.starts_with("DATABASE_URL"), "{err}");
            assert!(!err.contains(PASSWORD), "{err}");
        }
    }
}

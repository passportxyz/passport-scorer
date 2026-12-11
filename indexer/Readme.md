## Indexer database connection

The indexer reads its database settings from the environment:

- `DATABASE_URL`, a `postgres://` or `postgresql://` URL. When it is set and not empty, it supplies the user, password, database, port and `sslmode`, and `DB_USER`, `DB_PASSWORD`, `DB_NAME` and `DB_PORT` are ignored. Percent-encode special characters in the password. `sslmode` may be `disable`, `prefer` (the default) or `require`.
  - If `DB_HOST` is also set and not empty, it replaces the URL's host, both as the address to connect to and as the name TLS verifies. Use it when the server certificate names a DNS name but the URL holds an IP address. The URL must then name a single host.
- Otherwise `DB_USER`, `DB_PASSWORD`, `DB_NAME`, `DB_HOST` and `DB_PORT`, all required.

`CERT_FILE` is required either way. A path turns on TLS, and the CA certificates in that file are the only ones trusted. An empty value connects without TLS, so a URL with `sslmode=require` then fails to connect.

`DB_TLS_VERIFY` sets how the server certificate is checked when TLS is on:

- `full` (the default when unset or empty): the certificate must chain to a CA in `CERT_FILE`, be within its validity period and name the host the indexer connects to.
- `ca`: the same, except the names are not checked. Use it only when the CA in `CERT_FILE` issues certificates for this one server, so the chain alone identifies it, and the certificate's names cannot be matched (for example, a name written with a trailing dot, which never matches). It needs `CERT_FILE`.

Any other value stops the indexer at startup.

## Foundry

**Foundry is a blazing fast, portable and modular toolkit for Ethereum application development written in Rust.**

Foundry consists of:

-   **Forge**: Ethereum testing framework (like Truffle, Hardhat and DappTools).
-   **Cast**: Swiss army knife for interacting with EVM smart contracts, sending transactions and getting chain data.
-   **Anvil**: Local Ethereum node, akin to Ganache, Hardhat Network.
-   **Chisel**: Fast, utilitarian, and verbose solidity REPL.

## Documentation

https://book.getfoundry.sh/

## Usage

### Build

```shell
$ forge build
```

### Test

```shell
$ forge test
```

### Format

```shell
$ forge fmt
```

### Gas Snapshots

```shell
$ forge snapshot
```

### Anvil

```shell
$ anvil
```

### Deploy

```shell
$ forge script script/Counter.s.sol:CounterScript --rpc-url <your_rpc_url> --private-key <your_private_key>
```

### Cast

```shell
$ cast <subcommand>
```

### Help

```shell
$ forge --help
$ anvil --help
$ cast --help
```

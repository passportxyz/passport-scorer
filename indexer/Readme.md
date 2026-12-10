## Indexer database connection

The indexer reads its database settings from the environment:

- `DATABASE_URL`, a `postgres://` or `postgresql://` URL. When it is set and not empty, it wins and the `DB_*` variables are ignored. Percent-encode special characters in the password. `sslmode` may be `disable`, `prefer` (the default) or `require`.
- Otherwise `DB_USER`, `DB_PASSWORD`, `DB_NAME`, `DB_HOST` and `DB_PORT`, all required.

`CERT_FILE` is required either way. A path turns on TLS: the server certificate must chain to a CA in that file and name the host the indexer connects to. An empty value connects without TLS, so a URL with `sslmode=require` then fails to connect.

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

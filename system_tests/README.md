# 🚀 API Testing Framework

An API uptime & validity testing suite built with TypeScript and Jest!

## ✨ Features

## 🛠️ Setup

- 🔄 Dynamic API testing with a unified request interface
- 🔐 Modular authentication strategies
- ✅ Jest-based response validation
- 🎯 Type-safe and developer-friendly

## Setup

```bash
yarn install
```

Create a `.env` file with your configuration:

```bash
cp .env.example .env
```

## Usage

```bash
# Run tests
yarn test
```

## Run as a container

The `Dockerfile` runs the suite once and exits with Jest's status, for a scheduled job such as Cloud Run. It reads the
same variables as `.env.example` from the environment; no `.env` file is copied into the image. The AWS Lambda path
(`index.mjs`) still loads them from Secrets Manager.

```bash
docker build -t passport-system-tests .
docker run --rm --env-file .env passport-system-tests
```

The container exits non-zero when any test fails after its retries, so the job execution fails and an alert on
failed executions fires. The Lambda (`index.mjs`) always returns status 200 and reports the outcome as
`testsPassed` in its response body.

Each failing test is retried before it counts as failed (`jest.retryTimes` in `jest/setupAfterEnv.js`). Set
`SYSTEM_TESTS_RETRIES` to change how many times; it defaults to 4, as on the Lambda, and `0` turns retries off.

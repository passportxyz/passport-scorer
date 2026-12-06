# Runs the system tests once and exits with Jest's status, for a scheduled job
# (Cloud Run). Configuration comes from the environment, as in .env.example.
FROM docker.io/node:22.14.0-slim

WORKDIR /app

COPY package.json yarn.lock ./
RUN yarn install --frozen-lockfile && yarn cache clean

COPY . .

CMD ["node_modules/.bin/jest", "--runInBand"]

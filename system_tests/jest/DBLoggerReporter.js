const { Pool } = require("pg");

// With DATABASE_SSL_CA (a PEM), the server certificate must chain to that CA,
// but its names are not checked: Cloud SQL's certificate does not name the
// private IP the URL connects to. The URL's ssl* parameters are dropped,
// because pg lets them replace the ssl option given here.
function connectionOptions(connectionString, useSSL, ca) {
  if (!ca) {
    return { connectionString, ssl: useSSL };
  }
  const url = new URL(connectionString);
  for (const name of [...url.searchParams.keys()]) {
    if (name.startsWith("ssl")) {
      url.searchParams.delete(name);
    }
  }
  return {
    connectionString: url.toString(),
    ssl: { ca, rejectUnauthorized: true, checkServerIdentity: () => undefined },
  };
}

class SystemTestResultWriter {
  constructor(connectionString, useSSL, ca) {
    this.pool = new Pool({
      ...connectionOptions(connectionString, useSSL, ca),
      max: 2, // max number of clients in the pool
      idleTimeoutMillis: 30000,
    });
  }

  async query() {
    const client = await this.pool.connect();
    try {
      await client.query("BEGIN");
      const result = await client.query(...arguments);
      await client.query("COMMIT");
      return result;
    } catch (error) {
      console.error("Error executing query:", error);
      await client.query("ROLLBACK");
      throw error;
    } finally {
      client.release();
    }
  }

  async createOrGetTestRunId(timestamp) {
    if (this._runId === undefined) {
      const result = await this.query(
        "INSERT INTO passport_admin_systemtestrun (finished, timestamp) VALUES(false, $1) RETURNING id",
        [timestamp]
      );
      this._runId = result.rows[0].id;
    }
    return this._runId;
  }

  getRunId() {
    return this._runId;
  }

  async writeTestResult(testResult) {
    const runId = await this.createOrGetTestRunId(testResult.timestamp);

    const query = `
                INSERT INTO passport_admin_systemtestresult
                (name, category, success, error, timestamp, run_id)
                VALUES ($1, $2, $3, $4, $5, $6)
            `;

    const values = [
      testResult.testName,
      JSON.stringify(testResult.category), // Convert array to JSON
      testResult.status === "passed", // Convert to boolean
      testResult.error || null, // Handle undefined
      testResult.timestamp,
      runId,
    ];

    await this.query(query, values);
  }

  async finalizeTestRun() {
    const runId = this.getRunId();
    if (runId) {
      const query = `
        UPDATE passport_admin_systemtestrun
        SET finished = true
        WHERE id = $1
      `;

      const values = [runId];

      await this.query(query, values);
    }
  }

  async close() {
    try {
      await this.finalizeTestRun();
    } finally {
      await this.pool.end();
    }
  }
}

const TERMINAL_COLOR_CODE_REGEX = /[\u001b\u009b][[()#;?]*(?:[0-9]{1,4}(?:;[0-9]{0,4})*)?[0-9A-ORZcf-nqry=><]/g;

class DBLoggerReporter {
  getWriter() {
    if (!this.writer) {
      this.writer = new SystemTestResultWriter(
        process.env.DATABASE_URL,
        process.env.DATABASE_USE_SSL === "true",
        process.env.DATABASE_SSL_CA
      );
    }
    return this.writer;
  }

  async onTestResult(_test, testResult) {
    const writer = this.getWriter();
    const { testResults } = testResult;
    for (const result of testResults) {
      const { title, status, failureMessages, ancestorTitles } = result;
      await writer.writeTestResult({
        category: ancestorTitles,
        testName: title,
        status,
        error: failureMessages.join("\n").replace(TERMINAL_COLOR_CODE_REGEX, "") || null,
        timestamp: new Date(),
      });
    }
  }

  async onRunComplete() {
    if (this.writer) {
      await this.writer.close();
    }
  }
}

module.exports = DBLoggerReporter;

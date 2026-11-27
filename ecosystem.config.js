const path = require("path");

module.exports = {
  apps: [
    {
      name: "ha-agent",
      cwd: __dirname,
      script: "main.py",
      interpreter: path.join(__dirname, ".venv/bin/python"),
      instances: 1,
      exec_mode: "fork",
      autorestart: true,
      watch: false,
      max_restarts: 10,
      restart_delay: 2000,
      kill_timeout: 5000,
      merge_logs: true,
      env: {
        PYTHONUNBUFFERED: "1",
      },
    },
  ],
};

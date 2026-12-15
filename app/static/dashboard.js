(() => {
  const transactionList = document.querySelector("#transaction-list");
  const alertList = document.querySelector("#alert-list");
  const alertCount = document.querySelector("#alert-count");
  const replayStatus = document.querySelector("#replay-status");
  const buttons = Array.from(document.querySelectorAll("[data-scenario]"));
  const chartCanvas = document.querySelector("#risk-chart");
  const chartFallback = document.querySelector("#chart-fallback");
  const csrfInput = document.querySelector('input[name="csrf_token"]');
  const csrfToken = csrfInput ? csrfInput.value : "";
  let chart = null;
  let activeRunId = null;

  const riskClass = (score) => (score >= 0.8 ? "high" : score >= 0.5 ? "medium" : "low");
  const titleCase = (value) => value.replaceAll("_", " ").replace(/\b\w/g, (letter) => letter.toUpperCase());
  const emptyRow = (message) => {
    const row = document.createElement("tr");
    const cell = document.createElement("td");
    cell.colSpan = 5;
    cell.className = "empty-state";
    cell.textContent = message;
    row.append(cell);
    return row;
  };

  function renderTransactions(transactions) {
    transactionList.replaceChildren();
    if (!transactions.length) {
      transactionList.append(emptyRow("No transactions yet. Start a replay to populate the dashboard."));
      return;
    }

    for (const transaction of transactions) {
      const row = document.createElement("tr");
      const kind = riskClass(transaction.risk_score);
      row.className = `risk-row-${kind}`;
      const time = document.createElement("td");
      time.textContent = transaction.timestamp;
      const summary = document.createElement("td");
      const amount = document.createElement("strong");
      amount.textContent = `${titleCase(transaction.direction)} ${Number(transaction.amount).toFixed(2)}`;
      const receiver = document.createElement("span");
      receiver.className = "table-subtitle";
      receiver.textContent = transaction.receiver;
      summary.append(amount, receiver);
      const scenario = document.createElement("td");
      scenario.textContent = titleCase(transaction.scenario);
      const risk = document.createElement("td");
      const riskValue = document.createElement("span");
      riskValue.className = `risk-value ${kind}`;
      riskValue.textContent = `${Math.round(transaction.risk_score * 100)}%`;
      risk.append(riskValue);
      const status = document.createElement("td");
      if (transaction.alert_status) {
        const badge = document.createElement("span");
        badge.className = `status-badge status-${transaction.alert_status}`;
        badge.textContent = titleCase(transaction.alert_status);
        status.append(badge);
      } else {
        status.className = "muted";
        status.textContent = "—";
      }
      row.append(time, summary, scenario, risk, status);
      transactionList.append(row);
    }
  }

  function renderAlerts(alerts) {
    alertList.replaceChildren();
    alertCount.textContent = String(alerts.length);
    if (!alerts.length) {
      const empty = document.createElement("li");
      empty.className = "empty-state";
      empty.textContent = "No alerts yet. Try a demo scenario.";
      alertList.append(empty);
      return;
    }

    for (const alert of alerts) {
      const item = document.createElement("li");
      const dot = document.createElement("span");
      dot.className = `risk-dot ${riskClass(alert.risk_score)}`;
      const copy = document.createElement("div");
      copy.className = "alert-copy";
      const summary = document.createElement("strong");
      summary.textContent = `${titleCase(alert.direction)} ${Number(alert.amount).toFixed(2)} · ${alert.receiver}`;
      const reason = document.createElement("span");
      reason.textContent = alert.risk_reason;
      copy.append(summary, reason);
      if (alert.delivery_error) {
        const deliveryError = document.createElement("span");
        deliveryError.className = "delivery-error";
        deliveryError.textContent = `delivery failed: ${alert.delivery_error}`;
        copy.append(deliveryError);
      }
      if (alert.delivery_note) {
        const deliveryNote = document.createElement("span");
        deliveryNote.className = "delivery-note";
        deliveryNote.textContent = alert.delivery_note;
        copy.append(deliveryNote);
      }
      if (alert.status === "awaiting_reply") {
        const waiting = document.createElement("span");
        waiting.className = "sandbox-waiting";
        waiting.textContent = "Waiting for family to message +1 415 523 8886 (send 'status')";
        copy.append(waiting);
      }
      const badge = document.createElement("span");
      badge.className = `status-badge status-${alert.status}`;
      badge.textContent = titleCase(alert.status);
      item.append(dot, copy, badge);
      alertList.append(item);
    }
  }

  function updateChart(transactions) {
    if (!window.Chart) {
      chartFallback.hidden = false;
      return;
    }
    chartFallback.hidden = true;
    const chronological = [...transactions].reverse();
    const labels = chronological.map((transaction) => {
      const date = new Date(transaction.timestamp);
      return Number.isNaN(date.getTime()) ? transaction.timestamp : date.toLocaleString();
    });
    const scores = chronological.map((transaction) => Math.round(transaction.risk_score * 100));
    const colors = scores.map((score) => (score >= 80 ? "#c92a3a" : score >= 50 ? "#9a5b00" : "#11613c"));
    if (!chart) {
      chart = new window.Chart(chartCanvas, {
        type: "line",
        data: {
          labels,
          datasets: [{
            label: "Risk score",
            data: scores,
            borderColor: "#5b3df5",
            backgroundColor: "rgba(91, 61, 245, 0.10)",
            pointBackgroundColor: colors,
            pointBorderColor: colors,
            pointRadius: 4,
            fill: true,
            tension: 0.28,
          }],
        },
        options: {
          responsive: true,
          maintainAspectRatio: false,
          scales: {
            y: { min: 0, max: 100, ticks: { callback: (value) => `${value}%` } },
            x: { ticks: { maxTicksLimit: 8, maxRotation: 0 } },
          },
          plugins: { legend: { display: false } },
        },
      });
      return;
    }
    chart.data.labels = labels;
    chart.data.datasets[0].data = scores;
    chart.data.datasets[0].pointBackgroundColor = colors;
    chart.data.datasets[0].pointBorderColor = colors;
    chart.update("none");
  }

  async function refreshDashboard() {
    const response = await fetch("/api/dashboard");
    if (!response.ok) {
      throw new Error("Could not refresh dashboard data");
    }
    const data = await response.json();
    renderTransactions(data.transactions);
    renderAlerts(data.alerts);
    updateChart(data.transactions);

    if (activeRunId && data.latest_run && data.latest_run.id === activeRunId) {
      const run = data.latest_run;
      if (run.status === "running") {
        replayStatus.textContent = `${titleCase(run.scenario)} replay in progress…`;
        window.setTimeout(() => refreshDashboard().catch(showRefreshError), 500);
      } else {
        replayStatus.textContent = run.status === "failed"
          ? `Replay failed: ${run.error || "Unknown error"}`
          : `${titleCase(run.scenario)} replay complete.`;
        activeRunId = null;
        buttons.forEach((button) => { button.disabled = false; });
      }
    }
  }

  function showRefreshError(error) {
    replayStatus.textContent = error.message;
    buttons.forEach((button) => { button.disabled = false; });
  }

  buttons.forEach((button) => {
    button.addEventListener("click", async () => {
      buttons.forEach((item) => { item.disabled = true; });
      replayStatus.textContent = `Starting ${titleCase(button.dataset.scenario)} replay…`;
      try {
        const response = await fetch(`/demo/${encodeURIComponent(button.dataset.scenario)}`, {
          method: "POST",
          headers: {
            "Accept": "application/json",
            "X-CSRF-Token": csrfToken,
          },
        });
        const result = await response.json();
        if (!response.ok) {
          throw new Error(result.error || "Could not start replay");
        }
        activeRunId = result.run_id;
        await refreshDashboard();
      } catch (error) {
        showRefreshError(error);
      }
    });
  });

  const initialDashboard = JSON.parse(document.querySelector("#initial-dashboard").textContent);
  updateChart(initialDashboard.transactions);
  if (initialDashboard.latest_run && initialDashboard.latest_run.status === "running") {
    activeRunId = initialDashboard.latest_run.id;
    buttons.forEach((button) => { button.disabled = true; });
    refreshDashboard().catch(showRefreshError);
  }
})();

"use strict";

const byId = id => document.getElementById(id);
const formatEnergy = wh => (wh / 1000).toLocaleString(undefined, { maximumFractionDigits: 3 }) + " kWh";
const siteName = id => config?.locations?.[id] ??
  id.split("-").map(word => word.charAt(0).toUpperCase() + word.slice(1)).join(" ");
const sleep = ms => new Promise(resolve => setTimeout(resolve, ms));
const node = (tag, text) => {
  const element = document.createElement(tag);
  if (text !== undefined) element.textContent = text;
  return element;
};

let config;
let accessToken = sessionStorage.getItem("campus-access");
let profile;
let cursor;
let jobs = new Map();
let historyVersion = 0;
let detailVersion = 0;
let reportUrl;
let pendingSubmission;
let meterReadings = [];
let passwordChallenge;

async function request(path, options = {}) {
  const headers = new Headers(options.headers);
  const session = accessToken;
  if (session) headers.set("Authorization", "Bearer " + session);
  const result = await fetch(path, { ...options, headers });
  const data = await result.json();
  if (result.status === 401 && session === accessToken && path.startsWith("/portal/")) clearSession();
  if (!result.ok) {
    const error = new Error(data.error || data.message || "The request failed.");
    error.code = data.code;
    throw error;
  }
  return data;
}

function clearSession() {
  accessToken = null;
  profile = null;
  sessionStorage.removeItem("campus-access");
  historyVersion++;
  detailVersion++;
  cursor = undefined;
  jobs.clear();
  pendingSubmission = undefined;
  meterReadings = [];
  byId("workspace").hidden = true;
  byId("account").hidden = true;
  byId("entry").hidden = false;
  byId("auth-forms").hidden = config?.mode !== "cognito";
  passwordChallenge = undefined;
  showAuthForm("sign-in-form");
  byId("local-sign-in").hidden = config?.mode !== "local";
  byId("job-rows").replaceChildren();
  byId("reading-rows").replaceChildren();
  byId("hours").replaceChildren();
  byId("readings").value = "";
  byId("csv-file").value = "";
  byId("filter-site").value = "";
  byId("detail").hidden = true;
  byId("submit-error").hidden = true;
  byId("sign-in-password").value = "";
  byId("register-password").value = "";
  byId("new-password").value = "";
  byId("sign-in-status").textContent = "";
  if (reportUrl) URL.revokeObjectURL(reportUrl);
}

const authForms = ["sign-in-form", "registration-form", "password-form"];

function showAuthForm(id, message = "") {
  for (const name of authForms) byId(name).hidden = name !== id;
  byId("sign-in-status").textContent = message;
}

async function postJson(path, data) {
  return request(path, { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(data) });
}

async function finishSignIn(result, username) {
  if (result.new_password_required) {
    passwordChallenge = { username, session: result.session };
    showAuthForm("password-form", "Choose a new password to finish signing in.");
    return;
  }
  accessToken = result.access_token;
  sessionStorage.setItem("campus-access", accessToken);
  passwordChallenge = undefined;
  await showWorkspace();
}

function onAuthSubmit(formId, handler) {
  byId(formId).addEventListener("submit", async event => {
    event.preventDefault();
    const button = event.submitter;
    button.disabled = true;
    byId("sign-in-status").textContent = "Working…";
    try {
      await handler();
    } catch (error) {
      byId("sign-in-status").textContent = error.message;
    } finally {
      button.disabled = false;
    }
  });
}

async function showWorkspace() {
  profile = await request("/portal/me");
  const technician = profile.role === "technician";
  byId("entry").hidden = true;
  byId("workspace").hidden = false;
  byId("account").hidden = false;
  byId("account-name").textContent = profile.name;
  byId("role-name").textContent = technician ? "Technician" : "Supervisor";
  byId("workspace-title").textContent = technician ? "Meter submissions" : "Campus readings";
  byId("workspace-description").textContent = technician
    ? "Send readings and follow each submission through to its report."
    : "Review submissions, meter readings, and hourly reports across all locations.";
  byId("history-title").textContent = technician ? "My submissions" : "All location submissions";
  byId("submission").hidden = !technician;
  byId("site-filter").hidden = technician;
  byId("workspace-grid").classList.toggle("with-submission", technician);
  await loadJobs(true);
}

function formatReadingTime(value) {
  return value ? value.slice(0, 16).replace("T", " ") : "Unavailable";
}

function renderJobs() {
  const sorted = [...jobs.values()].sort((a, b) => b.created_at.localeCompare(a.created_at));
  const rows = sorted.map(job => {
    const row = node("tr");
    const status = node("span", job.status);
    status.className = "status " + job.status.toLowerCase();
    const statusCell = node("td");
    statusCell.append(status);
    const view = node("button", "View");
    const viewCell = node("td");
    view.type = "button";
    view.className = "quiet";
    view.setAttribute("aria-label", "View " + siteName(job.building) + " readings for " + job.date);
    view.addEventListener("click", () => openJob(job.job_id));
    viewCell.append(view);
    row.append(node("td", siteName(job.building)), node("td", formatReadingTime(job.reading_start)),
      node("td", formatReadingTime(job.reading_end)), statusCell, viewCell);
    return row;
  });
  byId("job-rows").replaceChildren(...rows);
  byId("job-table").hidden = sorted.length === 0;
  byId("more").hidden = !cursor;
  byId("history-status").textContent = sorted.length
    ? sorted.length + (cursor ? " submissions loaded" : " submissions")
    : cursor ? "No submissions on this page. Load more to continue." : "No submissions to show.";
}

async function loadJobs(reset) {
  const version = ++historyVersion;
  const button = byId("more");
  button.disabled = true;
  byId("history-status").textContent = "Loading submissions…";
  try {
    const params = new URLSearchParams();
    const site = byId("filter-site").value.trim();
    if (profile.role === "supervisor" && site) params.set("building", site);
    if (!reset && cursor) params.set("cursor", cursor);
    const page = await request("/portal/jobs?" + params);
    if (version !== historyVersion) return;
    if (reset) jobs = new Map();
    for (const job of page.jobs) jobs.set(job.job_id, job);
    cursor = page.next_cursor;
    renderJobs();
  } catch (error) {
    if (version === historyVersion) byId("history-status").textContent = error.message;
    if (!accessToken) byId("sign-in-status").textContent = "Sign in to continue.";
  } finally {
    if (version === historyVersion) button.disabled = false;
  }
}

function showReadings(batch) {
  meterReadings = batch.readings;
  byId("reading-rows").replaceChildren(...batch.readings.map(reading => {
    const row = node("tr");
    row.append(node("td", reading.timestamp), node("td", formatEnergy(reading.wh)));
    return row;
  }));
  byId("raw").hidden = false;
  drawReadings();
}

function drawReadings() {
  const graph = byId("reading-graph");
  const width = graph.clientWidth;
  const height = graph.clientHeight;
  if (!width || !height || !meterReadings.length) return;
  const density = window.devicePixelRatio || 1;
  graph.width = Math.round(width * density);
  graph.height = Math.round(height * density);
  const plot = graph.getContext("2d");
  plot.scale(density, density);
  plot.font = "12px system-ui";
  const palette = getComputedStyle(graph);
  const accent = palette.getPropertyValue("--accent").trim();
  const grid = palette.getPropertyValue("--line").trim();
  const labels = palette.getPropertyValue("--muted").trim();

  const left = 45;
  const right = width - 16;
  const top = 26;
  const bottom = height - 35;
  const tickWh = Math.max(100, Math.ceil(Math.max(...meterReadings.map(reading => reading.wh)) / 400) * 100);
  const times = meterReadings.map(reading => Date.parse(reading.timestamp));
  const start = times[0];
  const duration = times.at(-1) - start;
  const x = time => duration ? left + (time - start) / duration * (right - left) : (left + right) / 2;
  const y = wh => bottom - wh / (tickWh * 4) * (bottom - top);

  plot.fillStyle = labels;
  plot.fillText("kWh", 0, 15);
  for (let index = 0; index <= 4; index++) {
    const wh = tickWh * index;
    plot.strokeStyle = grid;
    plot.beginPath();
    plot.moveTo(left, y(wh));
    plot.lineTo(right, y(wh));
    plot.stroke();
    plot.textAlign = "right";
    plot.fillText(String(wh / 1000), left - 7, y(wh) + 4);
  }
  const tickCount = duration ? (width < 450 ? 3 : 5) : 1;
  for (let index = 0; index < tickCount; index++) {
    const time = tickCount === 1 ? start : start + index * duration / (tickCount - 1);
    plot.textAlign = index === 0 && duration ? "left" : index === tickCount - 1 && duration ? "right" : "center";
    plot.fillText(new Date(time).toISOString().slice(11, 16), x(time), bottom + 18);
  }
  plot.textAlign = "right";
  plot.fillText("UTC", right, height - 2);
  plot.strokeStyle = accent;
  plot.lineWidth = 2;
  plot.beginPath();
  meterReadings.forEach((reading, index) => {
    const point = [x(times[index]), y(reading.wh)];
    if (index === 0) plot.moveTo(...point);
    else plot.lineTo(...point);
  });
  plot.stroke();
  plot.fillStyle = accent;
  meterReadings.forEach((reading, index) => {
    plot.beginPath();
    plot.arc(x(times[index]), y(reading.wh), 2.5, 0, Math.PI * 2);
    plot.fill();
  });
}

new ResizeObserver(drawReadings).observe(byId("reading-graph"));

function showReport(report) {
  const peak = report.peak_interval;
  byId("summary").textContent = formatEnergy(report.total_wh) + " total · Peak interval " +
    peak.timestamp.slice(11, 16) + " UTC (" + formatEnergy(peak.wh) + ")";
  const maximum = Math.max(1, ...report.hourly.map(row => row.wh));
  byId("hours").replaceChildren(...report.hourly.map(row => {
    const hour = row.hour.slice(11, 16);
    const bar = node("meter");
    bar.max = maximum;
    bar.value = row.wh;
    bar.setAttribute("aria-label", hour + " UTC, " + formatEnergy(row.wh));
    const line = node("div");
    line.className = "hour";
    line.append(node("span", hour), bar, node("span", formatEnergy(row.wh)));
    return line;
  }));
  if (reportUrl) URL.revokeObjectURL(reportUrl);
  reportUrl = URL.createObjectURL(new Blob([JSON.stringify(report, null, 2)], { type: "application/json" }));
  byId("download").href = reportUrl;
  byId("report").hidden = false;
}

async function openJob(jobId) {
  const version = ++detailVersion;
  const current = () => version === detailVersion;
  const path = "/portal/jobs/" + encodeURIComponent(jobId);
  const detail = byId("detail");
  detail.hidden = false;
  byId("report").hidden = true;
  byId("raw").hidden = true;
  byId("detail-title").textContent = "Reading details";
  byId("detail-status").textContent = "Loading readings…";
  byId("detail-title").focus({ preventScroll: true });
  detail.scrollIntoView({ block: "start" });
  let readingsLoaded = false;
  try {
    for (let attempt = 0; attempt < 180 && current(); attempt++) {
      const job = await request(path);
      if (!current()) return;
      byId("detail-title").textContent = siteName(job.building) + " · " + job.date;
      const status = job.error || job.status;
      if (byId("detail-status").textContent !== status) byId("detail-status").textContent = status;
      if (jobs.has(job.job_id) && jobs.get(job.job_id).status !== job.status) {
        jobs.set(job.job_id, job);
        renderJobs();
      }
      if (!readingsLoaded && job.status !== "QUEUED") {
        const batch = await request(path + "/readings");
        if (!current()) return;
        showReadings(batch);
        readingsLoaded = true;
      }
      if (job.status === "FAILED") return;
      if (job.status === "COMPLETED") {
        const report = await request(path + "/report");
        if (current()) showReport(report);
        return;
      }
      await sleep(1500);
    }
    if (current()) byId("detail-status").textContent = "Still waiting. Reopen the submission to check again.";
  } catch (error) {
    if (current()) byId("detail-status").textContent = error.message;
    if (!accessToken) byId("sign-in-status").textContent = "Sign in to continue.";
  }
}

function parseReadings(csv) {
  const lines = csv.trim().split(/\r?\n/).filter(line => line.trim());
  if (/^timestamp\s*,\s*wh$/i.test(lines[0]?.trim())) lines.shift();
  if (!lines.length) throw new Error("Enter at least one reading.");
  return lines.map((line, index) => {
    const parts = line.split(",").map(part => part.trim());
    if (parts.length !== 2 || !parts[0] || !/^\d+$/.test(parts[1])) {
      throw new Error("Reading row " + (index + 1) + " needs a timestamp and an integer watt-hour value.");
    }
    return { timestamp: parts[0], wh: Number(parts[1]) };
  });
}

byId("show-sign-in").addEventListener("click", () => showAuthForm("sign-in-form"));
byId("show-registration").addEventListener("click", () => showAuthForm("registration-form"));
onAuthSubmit("registration-form", async () => {
  const username = byId("register-username").value;
  const password = byId("register-password").value;
  const role = byId("register-role").value;
  byId("register-password").value = "";
  await postJson("/auth/register", { username, password, role });
  byId("sign-in-username").value = username;
  showAuthForm("sign-in-form", "Account created. Sign in with your username and password.");
});

onAuthSubmit("sign-in-form", async () => {
  const username = byId("sign-in-username").value;
  const password = byId("sign-in-password").value;
  byId("sign-in-password").value = "";
  await finishSignIn(await postJson("/auth/sign-in", { username, password }), username);
});

onAuthSubmit("password-form", async () => {
  if (!passwordChallenge) {
    showAuthForm("sign-in-form", "Sign in again to set your password.");
    return;
  }
  const password = byId("new-password").value;
  byId("new-password").value = "";
  const result = await postJson("/auth/new-password", { ...passwordChallenge, password });
  await finishSignIn(result, passwordChallenge.username);
});

byId("sign-out").addEventListener("click", clearSession);
byId("local-sign-in").addEventListener("click", async event => {
  if (!event.target.dataset.role) return;
  accessToken = "local-" + event.target.dataset.role;
  sessionStorage.setItem("campus-access", accessToken);
  try {
    await showWorkspace();
  } catch (error) {
    byId("sign-in-status").textContent = error.message;
  }
});
byId("refresh").addEventListener("click", () => loadJobs(true));
byId("more").addEventListener("click", () => loadJobs(false));
byId("site-filter").addEventListener("submit", event => {
  event.preventDefault();
  loadJobs(true);
});
byId("close-detail").addEventListener("click", () => {
  detailVersion++;
  byId("detail").hidden = true;
  byId("refresh").focus();
});
function fillSample(retry) {
  const date = new Date();
  if (retry) date.setUTCDate(date.getUTCDate() - 1 - Math.floor(Math.random() * 90));
  const day = date.toISOString().slice(0, 10);
  const startHour = Math.floor(Math.random() * 19);
  byId("interval").value = "60";
  byId("readings").value = [
    "timestamp,wh",
    ...Array.from({ length: 6 }, (_, index) => {
      const hour = String(startHour + index).padStart(2, "0");
      return day + "T" + hour + ":00:00Z," + (1000 + Math.floor(Math.random() * 8000));
    })
  ].join("\n");
}

byId("sample").addEventListener("click", () => {
  if (byId("building").reportValidity()) return submitReadings(true);
});
byId("csv-file").addEventListener("change", async event => {
  const file = event.target.files[0];
  if (!file) return;
  try {
    if (file.size > 512_000) throw new Error("Choose a CSV file smaller than 512 KB.");
    byId("readings").value = await file.text();
    byId("submit-error").hidden = true;
  } catch (error) {
    byId("submit-error").textContent = error.message;
    byId("submit-error").hidden = false;
  }
});
byId("submit-form").addEventListener("submit", event => {
  event.preventDefault();
  submitReadings(false);
});

async function submitReadings(sample) {
  const button = byId("submit-readings");
  const sampleButton = byId("sample");
  const errorBox = byId("submit-error");
  button.disabled = true;
  sampleButton.disabled = true;
  errorBox.hidden = true;
  const session = accessToken;
  try {
    let job;
    for (let attempt = 0; attempt < (sample ? 6 : 1); attempt++) {
      if (sample) fillSample(attempt > 0);
      const body = JSON.stringify({
        building: byId("building").value,
        interval_minutes: Number(byId("interval").value),
        readings: parseReadings(byId("readings").value)
      });
      if (pendingSubmission?.body !== body) pendingSubmission = { body, key: crypto.randomUUID() };
      try {
        job = await request("/portal/jobs", {
          method: "POST",
          headers: { "Content-Type": "application/json", "Idempotency-Key": pendingSubmission.key },
          body
        });
        break;
      } catch (error) {
        if (!sample || error.code !== "reading_conflict" || attempt === 5) throw error;
      }
    }
    if (session !== accessToken) return;
    pendingSubmission = undefined;
    byId("readings").value = "";
    byId("csv-file").value = "";
    jobs.set(job.job_id, job);
    renderJobs();
    openJob(job.job_id);
  } catch (error) {
    errorBox.textContent = error.message;
    errorBox.hidden = false;
    if (!accessToken) byId("sign-in-status").textContent = "Sign in to continue.";
  } finally {
    button.disabled = false;
    sampleButton.disabled = false;
  }
}

function setTheme(theme) {
  const bright = theme === "bright";
  document.documentElement.dataset.theme = bright ? "bright" : "dark";
  byId("theme-toggle").textContent = bright ? "Dark theme" : "Bright theme";
  const chromeColor = getComputedStyle(document.documentElement).getPropertyValue("--background").trim();
  document.querySelector('meta[name="theme-color"]').content = chromeColor;
  drawReadings();
}

byId("theme-toggle").addEventListener("click", () => {
  const theme = document.documentElement.dataset.theme === "bright" ? "dark" : "bright";
  setTheme(theme);
  try { localStorage.setItem("campus-theme", theme); } catch {}
});

let savedTheme;
try { savedTheme = localStorage.getItem("campus-theme"); } catch {}
setTheme(savedTheme);

async function initialize() {
  config = await request("/auth/config");
  for (const [id, label] of Object.entries(config.locations)) {
    for (const select of ["building", "filter-site"]) {
      const option = node("option", label);
      option.value = id;
      byId(select).append(option);
    }
  }
  byId("auth-forms").hidden = config.mode !== "cognito";
  byId("local-sign-in").hidden = config.mode !== "local";
  byId("sign-in-status").textContent = "";
  if (accessToken) await showWorkspace();
}

initialize().catch(error => {
  clearSession();
  byId("sign-in-status").textContent = error.message;
});

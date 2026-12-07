import { api } from "./api.js";
import { el, replaceChildren } from "./util.js";

let panel, ui, current, timer, requesting = false, submitting = false, diagnosing = false;

function build() {
  const zone = el("strong", {class: "sync-zone", text: "正在判定区域…"});
  const probes = el("span", {class: "sync-probes"});
  const dest = el("code");
  const endpoint = el("span", {class: "sync-probes"});
  const ak = el("input", {type: "password", autocomplete: "off", spellcheck: "false"});
  const sk = el("input", {type: "password", autocomplete: "new-password", spellcheck: "false"});
  const creds = el("span", {class: "sync-probes"});
  const proxyUrl = el("input", {type: "url", name: "proxy_url", required: "", spellcheck: "false"});
  const proxyUser = el("input", {type: "text", name: "username", autocomplete: "section-obsproxy username", required: "", spellcheck: "false"});
  const proxyPass = el("input", {type: "password", name: "password", autocomplete: "section-obsproxy current-password", required: ""});
  const diagnosticButton = el("button", {type: "button", class: "btn", text: "诊断 OBS 连通性", onclick: diagnose});
  const diagnosticLog = el("pre", {class: "sync-logs", hidden: "", role: "status", "aria-label": "OBS 诊断结果"});
  const proxyFields = el("fieldset", {class: "sync-proxy", hidden: "", disabled: ""},
    el("legend", {text: "访问 OBS 的 HTTP 代理"}),
    el("div", {class: "sync-fields"}, el("label", {}, "代理地址", proxyUrl),
      el("label", {}, "代理用户名", proxyUser), el("label", {}, "代理密码", proxyPass)),
    diagnosticButton, diagnosticLog);
  const action = el("button", {type: "submit", class: "btn btn-primary", disabled: "", text: "等待区域判定"});
  const error = el("p", {role: "alert", class: "sync-error"});
  const state = el("strong", {text: "暂无任务"});
  const stage = el("span");
  const progress = el("progress", {max: 100, "aria-label": "当前步骤进度"});
  const logs = el("pre", {class: "sync-logs", "aria-label": "任务日志"});
  const form = el("div", {class: "card sync-form"},
    el("h2", {class: "card-title", text: "同步操作"}),
    el("div", {}, dest, endpoint),
    el("div", {class: "sync-fields"}, el("label", {}, "OBS AK", ak), el("label", {}, "OBS SK", sk)),
    creds, el("form", {method: "post", autocomplete: "on", onsubmit: submit}, proxyFields, error, action));
  replaceChildren(panel,
    el("section", {class: "card"},
      el("h2", {class: "card-title", text: "黄蓝区同步"}),
      el("p", {class: "card-subtitle", text: "只支持蓝区向黄区单向同步生产库和测试库。"}),
      el("div", {class: "sync-location"}, zone, probes)),
    form, el("section", {class: "card"}, el("h2", {class: "card-title", text: "任务状态"}),
      el("div", {class: "sync-location"}, state, stage), progress, logs));
  progress.hidden = logs.hidden = true;
  return {zone, probes, dest, endpoint, ak, sk, creds, proxyFields, proxyUrl, proxyUser, proxyPass,
    diagnosticButton, diagnosticLog, action, error, state, stage, progress, logs};
}

function render(data) {
  current = data;
  const blue = data.zone === "blue", job = data.job, busy = job?.state === "running";
  ui.zone.textContent = blue ? "当前在蓝区" : "当前在黄区";
  ui.zone.dataset.zone = data.zone;
  ui.probes.textContent = Object.entries(data.probes).map(([ip, ok]) =>
    ip + (ok == null ? " 探测失败" : ok ? " 可达" : " 未响应")).join(" · ");
  ui.dest.textContent = "obs://" + data.bucket + "/" + data.prefix;
  ui.endpoint.textContent = " · " + data.endpoint;
  ui.creds.textContent = data.configured ? "已加载服务端凭据。留空即可使用，输入新凭据仅对本次有效。" : "请填写本次操作的 OBS 凭据。";
  ui.ak.placeholder = data.ak_suffix ? "••••" + data.ak_suffix : "Access Key";
  ui.sk.placeholder = data.configured ? "••••••••" : "Secret Key";
  if (!blue && ui.proxyFields.hidden) ui.proxyUrl.value = data.default_proxy_url;
  ui.proxyUser.required = ui.proxyPass.required = !data.proxy_credentials_configured;
  ui.proxyUser.placeholder = ui.proxyPass.placeholder = data.proxy_credentials_configured ? "留空使用启动环境的代理凭据" : "";
  ui.proxyFields.hidden = blue;
  ui.proxyFields.disabled = blue || submitting;
  ui.action.textContent = blue ? "一键备份" : "一键恢复";
  ui.action.className = blue ? "btn btn-primary" : "btn btn-danger";
  ui.action.disabled = busy || submitting;
  ui.ak.disabled = ui.sk.disabled = (blue && busy) || submitting;
  const status = {running: "进行中", success: "成功", failed: "失败"};
  ui.state.textContent = job ? (job.action === "backup" ? "备份" : "恢复") + status[job.state] : "暂无任务";
  const end = job?.ended || Math.floor(Date.now()/1000);
  ui.stage.textContent = job ? job.stage + (busy && job.percent != null ? " · " + job.percent + "%" : "") +
    (job.stage_started ? " · 本步 " + Math.max(0,end-job.stage_started) + " 秒" : "") +
    " · 总计 " + Math.max(0,end-job.started) + " 秒" : "";
  ui.progress.hidden = !busy;
  if (job?.percent != null) ui.progress.value = job.percent;
  else ui.progress.removeAttribute("value");
  ui.logs.hidden = !job?.logs.length;
  const lines = job?.logs.join("\n") || "";
  if (lines !== ui.logs.textContent) {
    ui.logs.textContent = lines;
    ui.logs.scrollTop = ui.logs.scrollHeight;
  }
}

async function poll() {
  clearTimeout(timer);
  if (requesting || !panel.classList.contains("is-active")) return;
  requesting = true;
  try {
    render(await api.syncStatus());
    if (ui.error.dataset.connection) {
      ui.error.textContent = ""; delete ui.error.dataset.connection;
    }
  } catch (err) {
    ui.error.dataset.connection = "1";
    ui.error.textContent = "同步状态暂时不可用：" + err.message;
    ui.action.disabled = true;
  } finally {
    requesting = false;
    if (panel.classList.contains("is-active")) timer = setTimeout(poll, current?.job?.state === "running" ? 1000 : 5000);
  }
}

async function rememberProxyCredentials(username, password) {
  // The form submits with fetch, so browsers may not see a login navigation.
  if (!window.isSecureContext || !window.PasswordCredential || !navigator.credentials?.store) return;
  try {
    await navigator.credentials.store(new PasswordCredential({id: username, password}));
  } catch {
    // The browser or user may decline to save these credentials.
  }
}

function credentials() {
  const ak = ui.ak.value.trim(), sk = ui.sk.value.trim();
  if (Boolean(ak) !== Boolean(sk) || (!current.configured && !ak)) throw Error("请同时填写 AK 和 SK。");
  const body = {ak, sk};
  if (current.zone === "yellow") Object.assign(body, {proxy_url: ui.proxyUrl.value.trim(),
    proxy_username: ui.proxyUser.value, proxy_password: ui.proxyPass.value});
  return body;
}

async function diagnose() {
  if (current?.zone !== "yellow" || diagnosing || !ui.proxyUrl.form.reportValidity()) return;
  diagnosing = ui.diagnosticButton.disabled = true;
  ui.diagnosticLog.hidden = false;
  ui.diagnosticLog.textContent = "正在从黄区面板通过当前代理检查 OBS。网络检查限时 25 秒。";
  try {
    const result = await api.syncDiagnose(credentials());
    ui.diagnosticLog.textContent = [result.ok ? "诊断通过" : "诊断失败", ...result.logs].join("\n");
  } catch (err) {
    ui.diagnosticLog.textContent = "诊断失败：" + err.message;
  } finally {
    diagnosing = ui.diagnosticButton.disabled = false;
  }
}

async function submit(event) {
  event.preventDefault();
  if (!current || ui.action.disabled || submitting) return;
  ui.error.textContent = "";
  let body;
  try { body = credentials(); }
  catch (err) { ui.error.textContent = err.message; return; }
  const restore = current.zone === "yellow";
  if (restore && !window.confirm("将用最新完整备份替换黄区生产库和测试库。切换时两个数据库会短暂离线。确认恢复？")) return;
  submitting = ui.action.disabled = true;
  try {
    await api.syncStart({...body, action: restore ? "restore" : "backup", confirmed: restore});
    ui.ak.value = ui.sk.value = "";
    if (restore) void rememberProxyCredentials(body.proxy_username, body.proxy_password);
  } catch (err) { ui.error.textContent = err.message; }
  finally { submitting = false; await poll(); }
}

export function activate(target) {
  if (!ui) { panel = target; ui = build(); }
  poll();
}

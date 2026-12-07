import { api } from "./api.js";
import { el, replaceChildren } from "./util.js";

let panel, ui, current, timer, requesting = false, submitting = false;

function build() {
  const zone = el("strong", {class: "sync-zone", text: "正在判定区域…"});
  const probes = el("span", {class: "sync-probes"});
  const dest = el("code");
  const endpoint = el("span", {class: "sync-probes"});
  const ak = el("input", {type: "password", autocomplete: "off", spellcheck: "false"});
  const sk = el("input", {type: "password", autocomplete: "new-password", spellcheck: "false"});
  const creds = el("span", {class: "sync-probes"});
  const action = el("button", {type: "submit", class: "btn btn-primary", disabled: "", text: "等待区域判定"});
  const error = el("p", {role: "alert", class: "sync-error"});
  const state = el("strong", {text: "暂无任务"});
  const stage = el("span");
  const progress = el("progress", {max: 100, "aria-label": "当前步骤进度"});
  const logs = el("pre", {class: "sync-logs", "aria-label": "任务日志"});
  const form = el("form", {class: "card sync-form", onsubmit: submit},
    el("h2", {class: "card-title", text: "同步操作"}),
    el("div", {}, dest, endpoint),
    el("div", {class: "sync-fields"}, el("label", {}, "OBS AK", ak), el("label", {}, "OBS SK", sk)),
    creds, error, action);
  replaceChildren(panel,
    el("section", {class: "card"},
      el("h2", {class: "card-title", text: "黄蓝区同步"}),
      el("p", {class: "card-subtitle", text: "只支持蓝区向黄区单向同步生产库和测试库。"}),
      el("div", {class: "sync-location"}, zone, probes)),
    form, el("section", {class: "card"}, el("h2", {class: "card-title", text: "任务状态"}),
      el("div", {class: "sync-location"}, state, stage), progress, logs));
  progress.hidden = logs.hidden = true;
  return {zone, probes, dest, endpoint, ak, sk, creds, action, error, state, stage, progress, logs};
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
  ui.action.textContent = blue ? "一键备份" : "一键恢复";
  ui.action.className = blue ? "btn btn-primary" : "btn btn-danger";
  ui.action.disabled = ui.ak.disabled = ui.sk.disabled = busy || submitting;
  const status = {running: "进行中", success: "成功", failed: "失败"};
  ui.state.textContent = job ? (job.action === "backup" ? "备份" : "恢复") + status[job.state] : "暂无任务";
  ui.stage.textContent = job ? job.stage + (busy && job.percent != null ? " · " + job.percent + "%" : "") +
    " · " + Math.max(0,(job.ended || Math.floor(Date.now()/1000))-job.started) + " 秒" : "";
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

async function submit(event) {
  event.preventDefault();
  if (!current || ui.action.disabled || submitting) return;
  ui.error.textContent = "";
  const ak = ui.ak.value.trim(), sk = ui.sk.value.trim();
  if (Boolean(ak) !== Boolean(sk) || (!current.configured && !ak)) {
    ui.error.textContent = "请同时填写 AK 和 SK。"; return;
  }
  const restore = current.zone === "yellow";
  if (restore && !window.confirm("将用最新完整备份替换黄区生产库和测试库。切换时两个数据库会短暂离线。确认恢复？")) return;
  submitting = ui.action.disabled = true;
  try {
    await api.syncStart({action: restore ? "restore" : "backup", ak, sk, confirmed: restore});
    ui.ak.value = ui.sk.value = "";
  } catch (err) { ui.error.textContent = err.message; }
  finally { submitting = false; await poll(); }
}

export function activate(target) {
  if (!ui) { panel = target; ui = build(); }
  poll();
}

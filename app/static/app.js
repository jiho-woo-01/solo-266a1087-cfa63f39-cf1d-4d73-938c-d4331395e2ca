/* Orders index operations console — no frameworks, no external assets. */
(function () {
  "use strict";

  var $ = function (id) { return document.getElementById(id); };
  var state = null;
  var actionPending = {};

  // -------------------------------------------------------------------------
  // API helpers
  // -------------------------------------------------------------------------

  function api(path, body) {
    var opts = {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: body === undefined ? "{}" : JSON.stringify(body)
    };
    return fetch(path, opts).then(function (resp) {
      return resp.json().catch(function () { return { ok: false, error: { message: "非 JSON 响应" } }; })
        .then(function (data) {
          if (!resp.ok || data.ok === false) {
            var err = (data && data.error) || {};
            var e = new Error(err.message || ("HTTP " + resp.status));
            e.code = err.code;
            e.data = data;
            throw e;
          }
          return data;
        });
    });
  }

  function toast(message, kind) {
    var el = document.createElement("div");
    el.className = "toast t-" + (kind || "info");
    el.textContent = message;
    $("toast-stack").appendChild(el);
    setTimeout(function () {
      el.style.transition = "opacity .4s";
      el.style.opacity = "0";
      setTimeout(function () { el.remove(); }, 420);
    }, 5200);
  }

  function withButton(id, key, fn) {
    var btn = $(id);
    btn.addEventListener("click", function () {
      if (actionPending[key]) return;
      actionPending[key] = true;
      var original = btn.innerHTML;
      btn.dataset.busy = "1";
      btn.innerHTML = '<span class="spinner"></span>' + btn.textContent.trim();
      fn()
        .then(function (data) {
          if (data && data.message) {
            var kind = data.reused || data.already_ready || data.already_absent ? "info" : "success";
            toast(data.message, kind);
          }
        })
        .catch(function (err) {
          toast(err.message || String(err), "error");
        })
        .finally(function () {
          actionPending[key] = false;
          delete btn.dataset.busy;
          btn.innerHTML = original;
          refresh();
        });
    });
  }

  // -------------------------------------------------------------------------
  // Actions
  // -------------------------------------------------------------------------

  withButton("btn-hold-begin", "holdBegin", function () {
    return api("/api/hold/begin", {});
  });
  withButton("btn-hold-commit", "holdCommit", function () {
    return api("/api/hold/commit", {}).then(function (d) {
      var r = d && d.renumbered;
      if (r) {
        showHoldReceipt(
          "⚠️ 暂留订单提交时，原号不高于发号下限（" + esc(r.floor_order_no) +
          "），已换号后入库：<br>原号 <strong data-testid='renumber-old'>" +
          esc(r.old_order_no) + "</strong> → 新号 <strong data-testid='renumber-new'>" +
          esc(r.new_order_no) + "</strong>"
        );
        toast("暂留订单已换号提交：" + r.old_order_no + " → " + r.new_order_no, "info");
      } else {
        showHoldReceipt("✅ 暂留订单已提交，其它等待中的建索引流程将继续推进" +
          (d && d.order_no ? "（订单号 " + esc(d.order_no) + "）" : ""));
        toast("暂留订单已提交，其它等待中的建索引流程将继续推进", "success");
      }
      return d;
    }).catch(function (err) {
      if (err.code === "ORDER_NO_EXHAUSTED") {
        showHoldReceipt("❌ " + esc(err.message));
      }
      throw err;
    });
  });
  withButton("btn-hold-rollback", "holdRollback", function () {
    return api("/api/hold/rollback", {}).then(function (d) {
      toast("暂留事务已回滚，未提交订单已撤销", "info");
      return d;
    });
  });

  function showHoldReceipt(html) {
    var old = $("hold-receipt");
    if (old) old.remove();
    var box = document.createElement("div");
    box.id = "hold-receipt";
    box.className = "hold-receipt";
    box.setAttribute("data-testid", "hold-receipt");
    box.innerHTML = html;
    $("hold-panel").insertAdjacentElement("afterend", box);
  }

  withButton("btn-floor-set", "floorSet", function () {
    var input = $("floor-input");
    var value = (input.value || "").trim();
    if (!value) {
      toast("请填写财务回单上最大的 SO 订单号", "error");
      return Promise.reject(new Error("请填写财务回单上最大的 SO 订单号"));
    }
    return api("/api/numbering/floor", { order_no: value }).then(function (d) {
      if (d.raised) input.value = "";
      return d;
    });
  });

  withButton("btn-quick-order", "quickOrder", function () {
    return api("/api/orders", {}).then(function (d) {
      var box = document.createElement("div");
      box.className = "ok-box";
      box.setAttribute("data-testid", "quick-order-success");
      box.innerHTML = "✅ 新事务已提交：<strong>" + esc(d.order.order_no) +
        "</strong>（id=" + d.order.id + "，" + fmtMoney(d.order.amount) +
        "），耗时 <strong>" + d.elapsed_ms + " ms</strong>";
      var qr = $("quick-result");
      qr.innerHTML = "";
      qr.appendChild(box);
      toast("新订单已在独立事务中提交（" + d.elapsed_ms + " ms）", "success");
      return d;
    }).catch(function (err) {
      $("quick-result").innerHTML =
        '<div class="err-box" data-testid="quick-order-error">❌ ' + esc(err.message) + "</div>";
      throw err;
    });
  });

  withButton("btn-index-create", "create", function () {
    return api("/api/index/create", {});
  });
  withButton("btn-index-retry", "retry", function () {
    return api("/api/index/retry", {});
  });
  withButton("btn-index-cancel", "cancel", function () {
    return api("/api/index/cancel", {});
  });
  withButton("btn-index-cleanup", "cleanup", function () {
    return api("/api/index/cleanup", {});
  });

  // -------------------------------------------------------------------------
  // Rendering
  // -------------------------------------------------------------------------

  function esc(v) {
    if (v === null || v === undefined) return "";
    return String(v).replace(/[&<>"']/g, function (c) {
      return { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c];
    });
  }
  function fmtMoney(v) {
    if (v === null || v === undefined) return "-";
    return "¥" + Number(v).toFixed(2);
  }
  function fmtAge(s) {
    if (s === null || s === undefined) return "-";
    if (s < 60) return s + " 秒";
    var m = Math.floor(s / 60), sec = Math.round(s % 60);
    if (m < 60) return m + " 分 " + sec + " 秒";
    return Math.floor(m / 60) + " 时 " + (m % 60) + " 分";
  }

  function render(s) {
    state = s;
    document.documentElement.dataset.phase = s.index.phase;
    renderChips(s);
    renderPhase(s);
    renderMeta(s);
    renderHold(s);
    renderNumbering(s);
    renderBuild(s);
    renderBlockers(s);
    renderCommands(s);
    renderOrders(s);
    renderButtons(s);
    $("raw-json").textContent = JSON.stringify(s, null, 2);
  }

  function renderChips(s) {
    var db = $("db-chip");
    db.className = "chip chip-ok";
    db.textContent = "数据库：已连接";
    var w = $("worker-chip");
    if (s.worker && s.worker.alive) {
      w.className = "chip chip-ok";
      w.textContent = "执行器 worker：在线" +
        (s.worker.info && s.worker.info.host ? "（" + s.worker.info.host + "）" : "");
    } else {
      w.className = "chip chip-bad";
      w.textContent = "执行器 worker：无心跳（操作可能不会被执行）";
    }
  }

  function renderPhase(s) {
    var idx = s.index;
    var badge = $("phase-badge");
    badge.dataset.phase = idx.phase;
    badge.className = "badge badge-" + idx.phase;
    var live = (idx.phase === "building" || idx.phase === "waiting_old_tx" || idx.phase === "cleaning");
    badge.innerHTML = (live ? '<span class="pulse"></span>' : "") + esc(idx.phase_label);
  }

  function renderMeta(s) {
    var idx = s.index;
    function flag(v) {
      return v ? '<span class="flag-ok">true ✓</span>' : '<span class="flag-bad">false</span>';
    }
    $("index-meta").innerHTML =
      "<dt>索引名</dt><dd><code>" + esc(idx.name) + "</code>（表 <code>" + esc(idx.table) + "</code>）</dd>" +
      "<dt>目录存在</dt><dd>" + (idx.exists ? "是" : "否") + "</dd>" +
      "<dt>indisvalid</dt><dd>" + flag(idx.valid) + " <span class='hint' style='display:inline'>（能否被查询使用）</span></dd>" +
      "<dt>indisready</dt><dd>" + flag(idx.ready) + "</dd>" +
      "<dt>大小</dt><dd>" + esc(idx.size_pretty || "-") + "</dd>" +
      "<dt>定义</dt><dd>" + (idx.definition ? "<code>" + esc(idx.definition) + "</code>" : "—") + "</dd>";
  }

  function renderHold(s) {
    var h = s.hold;
    var panel = $("hold-panel");
    var begin = $("btn-hold-begin"), commit = $("btn-hold-commit"), rollback = $("btn-hold-rollback");
    if (h && h.active) {
      panel.classList.remove("hidden");
      panel.classList.add("hold-open");
      var oid = h.order_id, no = h.order_no;
      panel.innerHTML =
        '<div class="kv">' +
        "<dt>事务状态</dt><dd><span class='state-pill state-idleintx'>● " + esc(h.state || "idle in transaction") + "</span>（连接仍开着，订单未提交）</dd>" +
        "<dt>后端 PID</dt><dd><code>" + esc(h.backend_pid) + "</code></dd>" +
        "<dt>已持续</dt><dd><strong>" + fmtAge(h.xact_age_s) + "</strong></dd>" +
        "<dt>暂留订单</dt><dd>" + esc(no || "") + "（id=" + esc(oid) + "，" + fmtMoney(h.amount) + "，客户：" + esc(h.customer_name) + "）</dd>" +
        "</div>";
      begin.disabled = true;
      commit.disabled = false;
      rollback.disabled = false;
      begin.textContent = "已有暂留事务进行中";
    } else {
      panel.classList.add("hidden");
      panel.classList.remove("hold-open");
      panel.innerHTML = "";
      begin.disabled = !!actionPending.holdBegin;
      commit.disabled = true;
      rollback.disabled = true;
      begin.textContent = "开启事务并写入订单（暂不提交）";
      if (h && h.status === "lost") {
        panel.classList.remove("hidden");
        panel.innerHTML = "⚠️ 之前的暂留事务已不存在（服务/执行器重启会导致数据库回滚未提交事务），库中已无该未提交订单。";
      }
    }
  }

  function renderNumbering(s) {
    var n = s.numbering;
    var panel = $("floor-panel");
    var btn = $("btn-floor-set");
    if (!n) {
      panel.innerHTML = "尚未读取到发号状态";
      return;
    }
    btn.disabled = !!actionPending.floorSet || n.exhausted;
    var floorValue = Number(n.floor_value || 0);
    panel.innerHTML =
      '<div class="kv">' +
      "<dt>当前下限</dt><dd><strong data-testid='floor-value'>" + esc(n.floor_order_no) +
        "</strong>（" + (floorValue ? "登记于 " + esc(n.floor_updated_text || "—") : "尚未登记 · 保留库中现有最大号") + "）</dd>" +
      "<dt>已发出最大号</dt><dd><code>" + esc(n.last_order_no) + "</code></dd>" +
      "<dt>下一个号</dt><dd>" + (n.exhausted
        ? "<span class='flag-bad'>已用尽</span>（提示“发号失败”，新订单不入库）"
        : "<code data-testid='floor-next'>" + esc(n.next_order_no) + "</code>") + "</dd>" +
      "<dt>号码格式</dt><dd><code>" + esc(n.prefix) + "</code> + " + esc(n.digits) +
        " 位数字，最大 <code>" + esc(n.max_order_no) + "</code></dd>" +
      "<dt>规则</dt><dd>下限只升不降；并发登记取最大值；重启后继续显示并使用；登记不被暂留事务阻挡</dd>" +
      "</div>";
  }

  function renderBuild(s) {
    var b = s.build, panel = $("build-panel");
    if (b) {
      panel.classList.remove("hidden");
      panel.classList.add("build-live");
      panel.innerHTML =
        '<div class="kv">' +
        "<dt>构建会话</dt><dd>PID <code>" + esc(b.pid) + "</code> · " + esc(b.application_name || "") +
          (b.command_id ? " · 命令 #" + b.command_id : "") + "</dd>" +
        "<dt>语句时长</dt><dd>" + fmtAge(b.query_age_s) + "</dd>" +
        "<dt>等待事件</dt><dd>" + (b.wait_event_type ? esc(b.wait_event_type) + " / <strong>" + esc(b.wait_event) + "</strong>" : "无（可能正在扫描/排序索引数据）") + "</dd>" +
        "<dt>当前语句</dt><dd><code>" + esc(b.query || "").slice(0, 300) + "</code></dd>" +
        "</div>";
    } else if (s.cleanup_session) {
      var d = s.cleanup_session;
      panel.classList.remove("hidden");
      panel.classList.remove("build-live");
      panel.innerHTML =
        '<div class="kv"><dt>清理会话</dt><dd>PID <code>' + esc(d.pid) + "</code> · 已执行 " +
        fmtAge(d.query_age_s) + "</dd><dt>等待事件</dt><dd>" +
        (d.wait_event ? esc(d.wait_event_type) + " / <strong>" + esc(d.wait_event) + "</strong>（旧事务结束后会自动完成）" : "无") +
        "</dd></div>";
    } else {
      panel.classList.add("hidden");
      panel.innerHTML = "";
    }
  }

  function renderBlockers(s) {
    var tbody = $("blockers-table").querySelector("tbody");
    var rows = s.blockers || [];
    var building = s.index.phase === "building" || s.index.phase === "waiting_old_tx" || s.index.phase === "cleaning";
    $("blockers-hint").textContent = building
      ? "下列持有旧快照/事务的会话结束后，CONCURRENTLY 的等待阶段才会越过；期间新的短事务仍可提交。"
      : "当前没有进行中的索引 DDL；下表展示库中现存的事务会话。";

    if (!rows.length) {
      tbody.innerHTML = '<tr><td colspan="7" style="text-align:center;color:#94a3b8">没有打开的事务会话</td></tr>';
      return;
    }
    tbody.innerHTML = rows.map(function (r) {
      var judgement;
      if (r.blocks_build && (s.index.phase === "waiting_old_tx" || s.index.phase === "cleaning")) {
        judgement = '<span class="tag tag-block">阻挡 DDL</span>';
      } else {
        judgement = '<span class="tag tag-other">旧事务</span>';
      }
      if (r.is_hold) judgement += '<span class="tag tag-hold">本页暂留</span>';
      return "<tr class='" + (r.is_hold ? "is-hold" : "") + "'>" +
        "<td><code>" + esc(r.pid) + "</code></td>" +
        "<td>" + esc(r.application_name || r.usename || "") + "</td>" +
        "<td><span class='state-pill state-" + esc((r.state || "").replace(/\s/g, "")) + "'>" + esc(r.state || "") + "</span></td>" +
        "<td class='num'>" + fmtAge(r.xact_age_s) + "</td>" +
        "<td>" + (r.wait_event ? esc(r.wait_event_type) + "/" + esc(r.wait_event) : "-") + "</td>" +
        "<td>" + judgement + "</td>" +
        "<td title='" + esc(r.query || "") + "'>" + esc((r.query || "").slice(0, 80)) + "</td>" +
        "</tr>";
    }).join("");
  }

  var CMD_LABELS = {
    hold_begin: "开启暂留事务", hold_commit: "提交暂留订单", hold_rollback: "回滚暂留订单",
    index_create: "发起建索引", index_cleanup: "清理无效索引",
    numbering_floor: "登记发号下限"
  };

  function renderCommands(s) {
    var ul = $("command-log");
    var cmds = s.commands || [];
    if (!cmds.length) {
      ul.innerHTML = '<li class="st-queued">暂无操作记录</li>';
      return;
    }
    ul.innerHTML = cmds.map(function (c) {
      var result = "";
      if (c.result) {
        try {
          var r = c.result;
          var bits = [];
          if (r.reused) bits.push("沿用已有任务");
          if (r.already_ready) bits.push("索引已可用");
          if (r.already_absent) bits.push("索引本就不存在");
          if (r.created) bits.push("创建成功");
          if (r.cleaned) bits.push("残留已删除");
          if (r.held) bits.push("已暂留订单 " + (r.order && r.order.order_no));
          if (r.renumbered) bits.push("提交换号 " + r.renumbered.old_order_no +
            " → " + r.renumbered.new_order_no);
          if (r.committed) bits.push("已提交");
          if (r.rolled_back) bits.push("已回滚");
          if (r.pid) bits.push("PID " + r.pid);
          if (bits.length) result = '<div class="cmd-result">' + esc(bits.join(" · ")) + "</div>";
        } catch (e) { /* ignore */ }
      }
      return '<li class="st-' + esc(c.status) + '">' +
        '<div class="cmd-head">' +
        '<span class="cmd-name">#' + c.id + " " + esc(CMD_LABELS[c.cmd] || c.cmd) + "</span>" +
        '<span class="cmd-status">' + esc(c.status) + "</span>" +
        (c.backend_pid ? "<span>PID " + esc(c.backend_pid) + "</span>" : "") +
        '<span class="cmd-time">' + esc(c.created_text || "") + "</span>" +
        "</div>" +
        result +
        (c.error ? '<div class="cmd-error">' + esc(c.error) + "</div>" : "") +
        "</li>";
    }).join("");
  }

  function renderOrders(s) {
    $("order-count").textContent = Number(s.order_count || 0).toLocaleString();
    var tb = $("recent-orders").querySelector("tbody");
    var orders = s.recent_orders || [];
    if (!orders.length) {
      tb.innerHTML = '<tr><td colspan="6" style="text-align:center;color:#94a3b8">暂无订单</td></tr>';
      return;
    }
    tb.innerHTML = orders.map(function (o) {
      return "<tr><td>" + esc(o.id) + "</td><td><code>" + esc(o.order_no) + "</code></td>" +
        "<td>" + esc(o.customer_name) + "</td><td class='num'>" + fmtMoney(o.amount) + "</td>" +
        "<td>" + esc(o.status) + "</td><td>" + esc((o.created_at || "").replace("T", " ").slice(0, 19)) + "</td></tr>";
    }).join("");
  }

  function renderButtons(s) {
    var phase = s.index.phase;
    var create = $("btn-index-create");
    var retry = $("btn-index-retry");
    var cancel = $("btn-index-cancel");
    var cleanup = $("btn-index-cleanup");
    var guide = $("action-guidance");

    // Defaults by phase; busy clicks keep their spinner via dataset.busy.
    function setBtn(btn, disabled, text) {
      if (btn.dataset.busy) return; // click handler restores later
      btn.disabled = disabled;
      if (text) btn.textContent = text;
    }

    if (phase === "absent") {
      setBtn(create, false, "发起建索引");
      setBtn(retry, false, "重试建索引（=重新发起）");
      setBtn(cancel, true, "取消构建");
      setBtn(cleanup, true, "清理无效索引");
      guide.className = "guidance g-info";
      guide.textContent = "当前没有同名索引，可以发起 CREATE INDEX CONCURRENTLY；若库中存在旧事务，构建会停在等待阶段，但不影响新订单提交。";
    } else if (phase === "building" || phase === "waiting_old_tx") {
      setBtn(create, false, "再次发起（沿用在途构建）");
      setBtn(retry, true, "重试建索引");
      setBtn(cancel, false, "取消构建");
      setBtn(cleanup, true, "清理无效索引（构建中，禁止清理）");
      guide.className = "guidance " + (phase === "waiting_old_tx" ? "g-warn" : "g-info");
      guide.textContent = phase === "waiting_old_tx"
        ? "构建正在等待上表中的旧事务结束。此时点“发起建索引”不会新建第二个任务；新订单请用左侧按钮验证可正常提交。也可以提交/回滚本页暂留订单让构建继续。"
        : "索引正在构建中，重复发起会沿用同一在途任务；活动构建会话不能被当作残留清理。";
    } else if (phase === "cleaning") {
      setBtn(create, true, "发起建索引");
      setBtn(retry, true, "重试建索引（等待清理完成）");
      setBtn(cancel, true, "取消构建");
      setBtn(cleanup, true, "清理进行中…");
      guide.className = "guidance g-warn";
      guide.textContent = "DROP INDEX CONCURRENTLY 正在清理残留；若在等待旧事务，结束对应事务后会自动完成，完成前不能重试。";
    } else if (phase === "invalid") {
      setBtn(create, true, "发起建索引（需先清理）");
      setBtn(retry, true, "重试建索引（需先清理）");
      setBtn(cancel, true, "取消构建");
      setBtn(cleanup, false, "清理无效索引");
      guide.className = "guidance g-danger";
      guide.textContent = "pg_index 显示该索引 indisvalid=false 且没有活动构建会话：这是取消/失败留下的无效索引。请先清理；清理完成（索引消失）后重试按钮才会解锁。";
    } else if (phase === "ready") {
      setBtn(create, true, "索引已存在且可用");
      setBtn(retry, true, "重试建索引");
      setBtn(cancel, true, "取消构建");
      setBtn(cleanup, true, "清理无效索引");
      guide.className = "guidance g-ok";
      guide.textContent = "索引有效（indisvalid=true, indisready=true），重启 web 后仍会按数据库实况显示成功；有效索引会被保留，不会清理。";
    }
  }

  // -------------------------------------------------------------------------
  // Polling
  // -------------------------------------------------------------------------

  function refresh() {
    return fetch("/api/status").then(function (r) { return r.json(); }).then(function (s) {
      if (s && s.ok !== false) render(s);
    }).catch(function () {
      $("db-chip").className = "chip chip-bad";
      $("db-chip").textContent = "无法获取状态（web/数据库？）";
    });
  }

  refresh();
  setInterval(refresh, 1500);
})();

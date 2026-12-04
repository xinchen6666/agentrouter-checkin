"use strict";

(function () {
  function field(group, name) {
    return group.querySelector('[name="' + name + '"]');
  }

  function integer(value, max) {
    if (!/^\d+$/.test(String(value))) return null;
    const number = Number(value);
    return Number.isSafeInteger(number) && number >= 0 && number <= max ? number : null;
  }

  function dailyCron(value) {
    if (!/^(?:[01]\d|2[0-3]):[0-5]\d$/.test(value)) return null;
    const [hour, minute] = value.split(":").map(Number);
    return minute + " " + hour + " * * *";
  }

  function cronTime(value) {
    const parts = value.trim().split(/\s+/);
    if (parts.length !== 5 || parts.slice(2).some(part => part !== "*")) return null;
    const minute = integer(parts[0], 59);
    const hour = integer(parts[1], 23);
    return hour === null || minute === null ? null : String(hour).padStart(2, "0") + ":" + String(minute).padStart(2, "0");
  }

  function dailyDelay(group) {
    const minutes = integer(field(group, "jitter_minutes").value, 1440);
    const seconds = integer(field(group, "jitter_extra_seconds").value, 59);
    if (minutes === null || seconds === null || minutes * 60 + seconds > 86400) return null;
    return minutes * 60 + seconds;
  }

  function showSeconds(group) {
    const label = group.querySelector("[data-schedule-seconds]");
    if (Number(field(group, "jitter_extra_seconds").value) > 0) label.hidden = false;
  }

  function syncMode(group) {
    const mode = field(group, "schedule_mode").value;
    const previous = group.dataset.activeMode;
    if (previous && previous !== mode) {
      if (mode === "custom") {
        const cron = dailyCron(field(group, "daily_time").value);
        // Merely opening daily controls must not erase a complex existing rule.
        if (cron && (group.dataset.dailyChanged === "true" || cronTime(field(group, "cron_expr").value))) {
          field(group, "cron_expr").value = cron;
        }
        const delay = dailyDelay(group);
        if (delay !== null) field(group, "jitter_seconds").value = delay;
      } else {
        const time = cronTime(field(group, "cron_expr").value);
        if (time) field(group, "daily_time").value = time;
        const delay = integer(field(group, "jitter_seconds").value, 86400);
        if (delay !== null) {
          field(group, "jitter_minutes").value = Math.floor(delay / 60);
          field(group, "jitter_extra_seconds").value = delay % 60;
        }
        group.dataset.dailyChanged = "false";
        showSeconds(group);
      }
    }
    group.dataset.activeMode = mode;
    for (const panel of group.querySelectorAll("[data-schedule-panel]")) {
      const active = panel.dataset.schedulePanel === mode;
      panel.hidden = !active;
      for (const input of panel.querySelectorAll("input")) input.disabled = !active;
    }
  }

  function preview(group) {
    const form = group.closest("form");
    const site = form && form.querySelector('select[name="site_key"]');
    const selected = site && site.selectedOptions[0];
    const timezone = selected && selected.dataset.timezone || group.dataset.timezone;
    group.querySelector("[data-schedule-timezone]").textContent = timezone;
    const output = group.querySelector("[data-schedule-preview]");
    if (field(group, "schedule_mode").value === "custom") {
      output.textContent = "使用高级计划 · 按 " + timezone + " 执行";
      return;
    }
    const time = field(group, "daily_time").value;
    const delay = dailyDelay(group);
    const extra = field(group, "jitter_extra_seconds");
    const minutes = field(group, "jitter_minutes");
    minutes.setCustomValidity(delay === null ? "请填写 0 至 1440 分钟，总延迟不能超过 24 小时。" : "");
    extra.setCustomValidity(delay === null ? "额外秒数为 0 至 59，总延迟不能超过 24 小时。" : "");
    if (!dailyCron(time) || delay === null) {
      output.textContent = "请选择每天签到的时间，并填写有效的随机延迟。";
      return;
    }
    if (delay === 0) {
      output.textContent = "每天 " + time + " · 无随机延迟";
      return;
    }
    const [hour, minute] = time.split(":").map(Number);
    const end = hour * 3600 + minute * 60 + delay;
    const clock = String(Math.floor(end / 3600) % 24).padStart(2, "0") + ":" + String(Math.floor(end / 60) % 60).padStart(2, "0") + (end % 60 ? ":" + String(end % 60).padStart(2, "0") : "");
    output.textContent = "每天 " + time + "–" + (end >= 86400 ? "次日 " : "") + clock + " 随机安排（避峰或排队可能顺延）";
  }

  function initialise(root, reset = false) {
    if (!root) return;
    const groups = [];
    if (root.matches && root.matches("[data-schedule-fields]")) groups.push(root);
    if (root.querySelectorAll) groups.push(...root.querySelectorAll("[data-schedule-fields]"));
    for (const group of groups) {
      if (reset) {
        delete group.dataset.activeMode;
        delete group.dataset.dailyChanged;
        group.querySelector("[data-schedule-seconds]").hidden = Number(field(group, "jitter_extra_seconds").value) === 0;
      }
      syncMode(group);
      preview(group);
    }
  }

  document.addEventListener("change", function (event) {
    if (event.target.matches('select[name="site_key"]')) {
      initialise(event.target.closest("form"));
    }
    const group = event.target.closest("[data-schedule-fields]");
    if (!group) return;
    if (event.target.name === "daily_time") group.dataset.dailyChanged = "true";
    syncMode(group);
    preview(group);
  });
  document.addEventListener("input", function (event) {
    const group = event.target.closest("[data-schedule-fields]");
    if (!group) return;
    if (event.target.name === "daily_time") group.dataset.dailyChanged = "true";
    preview(group);
  });
  document.addEventListener("reset", function (event) {
    // Native reset completes after this event; discard the old mode then render.
    setTimeout(function () { initialise(event.target, true); }, 0);
  });
  document.addEventListener("DOMContentLoaded", function () { initialise(document); });
  document.addEventListener("htmx:load", function (event) { initialise(event.detail.elt); });
})();

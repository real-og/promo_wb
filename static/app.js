"use strict";

const $ = id => document.getElementById(id);
const rub = value => new Intl.NumberFormat("ru", {style: "currency", currency: "RUB"}).format(value);
const when = value => new Intl.DateTimeFormat("ru", {dateStyle: "medium", timeStyle: "short", timeZone: "Europe/Minsk"}).format(new Date(value));
const actions = {decline:"Пропустить", enter:"Войти", continue:"Продолжить", exit:"Выйти"};
let current;

function node(tag, value, className) {
  const element = document.createElement(tag);
  if (value !== undefined) element.textContent = value;
  if (className) element.className = className;
  return element;
}

function button(label, event) {
  const b = node("button", label);
  b.addEventListener("click", () => run(b, event));
  return b;
}

async function api(path, data, raw = false) {
  const options = data === undefined ? {} : {
    method:"POST", headers:{"Content-Type":raw ? "application/octet-stream" : "application/json"},
    body:raw ? data : JSON.stringify(data)
  };
  const response = await fetch(path, options);
  const result = await response.json();
  if (!response.ok) throw new Error(result.error);
  return result;
}

async function run(control, operation) {
  control.disabled = true;
  $("status").className = "";
  $("status").textContent = "Выполняется…";
  try {
    const message = await operation();
    $("status").textContent = message || "";
  } catch (error) {
    $("status").className = "danger";
    $("status").textContent = error.message;
  } finally {
    control.disabled = false;
  }
}

function tab(id) {
  for (const control of document.querySelectorAll("[data-tab]")) {
    const selected = control.dataset.tab === id;
    control.setAttribute("aria-pressed", selected);
    $(control.dataset.tab).hidden = !selected;
  }
}

function fillDecision(promo, nm) {
  const form = $("decision");
  form.elements.promo.value = promo;
  form.elements.nm.value = nm || "";
  tab("journal");
  form.elements.action.focus();
}

async function update() {
  current = await api("/api/dashboard");
  $("connection").textContent = current.connected ? "WB API · чтение" : "WB_TOKEN не задан";
  $("calendar-time").textContent = current.calendarFetched
    ? "Обновлено " + when(current.calendarFetched) : "Загрузите календарь для вашего кабинета.";
  $("sales-time").textContent = current.salesFetched
    ? "Продажи обновлены " + when(current.salesFetched) : "Загрузите продажи для трёхдневного отчёта.";
  $("cost-count").textContent = "Записей себестоимости: " + current.costCount;
  $("floors").textContent = Object.entries(current.floors).map(([nm, sum]) => nm + " · " + rub(sum / 100)).join("  |  ");
  $("alerts").replaceChildren(...current.alerts.map(a => a.kind === "auto"
    ? node("p", "Автоакция · проверьте настройки участия: " + a.name, "notice")
    : node("p", "Пора оценить 72 часа участия · артикул " + a.nm, "notice")));
  $("promotions").replaceChildren(...current.promotions.map(p => {
    const card = node("article");
    card.append(node("p", p.type === "auto" ? "Автоакция" : "Обычная акция", "muted"),
      node("h3", p.name), node("p", when(p.startDateTime) + " — " + when(p.endDateTime), "muted"),
      button("Открыть", () => showPromotion(p)));
    return card;
  }));
  $("decisions").replaceChildren(...current.decisions.map(d => {
    const card = node("article");
    card.append(node("h3", actions[d.action] + " · " + d.nm),
      node("p", "Акция " + d.promo + " · " + when(d.created), "muted"), node("p", d.reason));
    if (d.start) card.append(button("Отчёт за 72 часа", () => showReport(d.id)));
    return card;
  }));
}

function table(headers, rows) {
  const wrapper = node("div", undefined, "table-wrap");
  const t = node("table");
  const head = node("thead");
  const tr = node("tr");
  tr.append(...headers.map(label => node("th", label)));
  head.append(tr);
  const body = node("tbody");
  for (const row of rows) {
    const r = node("tr");
    for (const cell of row) {
      const td = node("td");
      if (cell instanceof Node) td.append(cell);
      else td.textContent = cell;
      r.append(td);
    }
    body.append(r);
  }
  t.append(head,body);
  wrapper.append(t);
  return wrapper;
}

async function showPromotion(p) {
  const {data} = await api("/api/sync",{target:"detail",promo:p.id,kind:p.type});
  const section = $("detail");
  const details = data.details;
  section.hidden = false;
  section.replaceChildren(node("h2", details.name || p.name),
    node("p", "В акции: " + (details.inPromoActionTotal ?? "—") + " · Вне акции: " + (details.notInPromoActionTotal ?? "—")),
    node("p", (details.advantages || []).join(" · "), "muted"),
    button("Записать решение по артикулу", () => fillDecision(p.id)));
  if (details.description) section.append(node("p", details.description));
  const price = node("p");
  const showPrice = async (nm, planned) => {
    const result = await api("/api/sync",{target:"price",nm});
    const sizes = result.data[0]?.sizes || [];
    const floor = current.floors[nm];
    const latest = new Map();
    for (const decision of current.decisions) {
      if (decision.nm === nm && !latest.has(decision.promo)) latest.set(decision.promo, decision);
    }
    const other = [...latest.values()].some(d => d.promo !== p.id && ["enter","continue"].includes(d.action));
    const formatted = sizes.map(s => rub(s.discountedPrice)).join(" · ");
    const alert = planned != null && floor != null && planned * 100 < floor
      || floor != null && sizes.some(s => s.discountedPrice * 100 < floor);
    price.className = alert ? "notice" : "muted";
    price.textContent = "Артикул " + nm + " · цена со скидкой: " + (formatted || "нет данных")
      + " · порог: " + (floor == null ? "не задан" : rub(floor / 100))
      + (alert ? " · Цена ниже порога" : "")
      + (other ? " · Есть решение о входе в другую акцию. Проверьте пересечение." : "");
  };
  if (details.type === "auto") {
    section.append(node("p", "WB API отдаёт только сводные данные автоакции. Состав и исключения проверяются в кабинете WB.", "notice"));
  }
  if (data.items.length) {
    section.append(table(["Артикул", "Участие", "Цена в календаре", "Плановая", "Порог", ""], data.items.map(item => {
      const controls = node("div");
      controls.append(button("Сверить цену", () => showPrice(item.id, item.planPrice)),
        button("Решение", () => fillDecision(p.id,item.id)));
      const floor = current.floors[item.id];
      return [item.id,item.inAction ? "Да" : "Нет",rub(item.price),rub(item.planPrice),
        floor == null ? "—" : rub(floor / 100), controls];
    })));
  }
  const lookup = node("form");
  const label = node("label", "Артикул для сверки цены");
  const input = node("input");
  input.type = "number"; input.min = 1; input.required = true;
  label.append(input);
  const check = node("button", "Проверить цену");
  lookup.append(label,check);
  lookup.addEventListener("submit", e => {
    e.preventDefault();
    run(check, () => showPrice(input.value));
  });
  section.append(lookup, price);
  section.scrollIntoView({block:"start"});
}

async function showReport(id) {
  const data = await api("/api/report?id=" + id);
  const section = $("report");
  section.hidden = false;
  const rows = [["Выкупы",data.baseline.sales,data.promotion.sales],
    ["Возвраты",data.baseline.returns,data.promotion.returns],
    ["Товар рекламировался",data.baseline.advertising ? "Да, по введённым данным" : "Не отмечено",
      data.promotion.advertising ? "Да, по введённым данным" : "Не отмечено"],
    ["Расходы на рекламу",rub(data.baseline.ads / 100),rub(data.promotion.ads / 100)],
    ["Дополнительные расходы WB",rub(data.baseline.wb / 100),rub(data.promotion.wb / 100)],
    ["Оценка прибыли",...["baseline","promotion"].map(k => data[k].profit == null ? "Недостаточно данных" : rub(data[k].profit / 100))]];
  const missing = [...new Set([...data.baseline.missing,...data.promotion.missing])];
  section.replaceChildren(node("h2",data.complete ? "Результат за 72 часа" : "Промежуточный результат"),
    node("p",when(data.start) + " — " + when(data.end) + " · база с " + when(data.baselineStart)),
    table(["Показатель","Неделей ранее","В акции"],rows),
    node("p",missing.length ? "Не хватает данных: " + missing.join(", ") : "Оценка по предварительным начислениям WB.", "notice"));
  if (data.baseline.profit !== null && data.promotion.profit !== null) {
    section.append(node("p","Разница в оценке прибыли: " + rub((data.promotion.profit - data.baseline.profit) / 100)));
  }
  section.scrollIntoView({block:"start"});
}

for (const b of document.querySelectorAll("[data-tab]")) b.addEventListener("click", () => tab(b.dataset.tab));
for (const b of document.querySelectorAll("[data-sync]")) b.addEventListener("click", () => run(b, async () => {
  await api("/api/sync",{target:b.dataset.sync});
  await update();
  return "Данные загружены";
}));
for (const id of ["decision","floor","expenses","costs"]) {
  const form = $(id);
  form.addEventListener("submit", e => {
    e.preventDefault();
    run(form.querySelector("button"), async () => {
      const data = Object.fromEntries(new FormData(form));
      if (id === "costs") {
        const result = await api("/api/costs?name=" + encodeURIComponent(data.file.name), data.file, true);
        await update();
        return "Импортировано: " + result.imported;
      }
      if (id === "expenses") data.advertising = form.elements.advertising.checked;
      await api("/api/" + id,data);
      await update();
      return "Сохранено в приложении";
    });
  });
}
$("forecast").addEventListener("submit", e => {
  e.preventDefault();
  const form = e.currentTarget;
  run(form.querySelector("button"), async () => {
    const result = await api("/api/forecast",Object.fromEntries(new FormData(form)));
    const output = $("forecast-result");
    const notes = [];
    if (result.floor == null) notes.push("Порог цены не задан.");
    if (result.belowFloor) notes.push("Цена ниже порога. Пропустите акцию при такой цене.");
    if (result.unitProfit == null) notes.push("Добавьте действующую себестоимость.");
    else {
      notes.push("На единицу: " + rub(result.unitProfit / 100) + ". За 72 часа: " + rub(result.profit / 100) + ".");
      if (result.unitProfit <= 0) notes.push("Продажа не принесёт положительной прибыли при этих условиях.");
    }
    output.className = result.belowFloor || result.unitProfit <= 0 ? "notice" : "muted";
    output.textContent = notes.join(" ");
  });
});
update().catch(error => { $("status").textContent = error.message; });

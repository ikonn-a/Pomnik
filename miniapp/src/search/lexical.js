// Подсказки для FTS расширяют набор кандидатов. Для подтверждения факта
// ниже отдельно проверяются автор, предмет вопроса и форма ответа.
const families = [
  ["переезд", "переезж", "переех", "переед"],
  ["учил", "учит", "учиш", "учус", "учеб", "учёб", "обуча", "окончил"],
  ["работ", "трудил", "тружус"],
  ["жил", "живу", "живе", "живё", "жить", "прожив", "прожил"],
  ["любим", "люблю", "любиш", "любит"],
];
const originTerms = ["откуда", "родом", "родн", "родин", "вырос", "родил"];
const stop = new Set((
  "а без бы был была были было в во где да для до его ее за и из или как какая какие какой " +
  "каком какого какую когда кто куда ли мне мы на о об он она они от откуда по про с со " +
  "тебе тебя ты у уже что это я дату дата дате вопрос сколько"
).split(" "));
const filler = /^(?:обсужд|обсуд|спрашив|спросил|говорил|напомни|рассказыв|помниш)/;

export function words(text) {
  return text.toLowerCase().match(/[\p{L}\p{N}]+/gu) ?? [];
}

function stem(token) {
  for (const forms of families) {
    if (forms.some(form => token.startsWith(form))) return forms[0];
  }
  if (!/^[а-яё]{5,}$/.test(token)) return token;
  const root = token.replace(/(?:ами|ями|ого|ему|ыми|ая|ия|ую|ию|ии|ый|ой|ом|ам|ах|ов|[аеиоуыюя])$/, "");
  return root.length >= 4 ? root : token;
}

function describe(tokens, title) {
  const subject = tokens.filter(word => !title.includes(word) && !stop.has(word) && !filler.test(word));
  const terms = [...new Set(subject.map(stem))];
  const has = pattern => tokens.some(token => pattern.test(token));
  if (has(/^(когда|дат[аеу]|числа)$/)) return { kind: "time", terms };
  if ((has(/^откуда$/) && !terms.length) || has(/^(родом|родин[аыеу]|родил(?:ся|ась|ись)|вырос(?:ла|ли)?)$/)
      || (has(/^родн/) && has(/^(город|кра[йя]|мест|стран|пос[её]л|сел)/))) {
    return { kind: "origin", terms: originTerms };
  }
  if (has(/^(где|куда|откуда)$/)) return { kind: "place", terms };
  if (has(/^сколько$/)) return { kind: "amount", terms };
  return { kind: "other", terms };
}

function literal(text) {
  return '"' + text.replaceAll('"', '""') + '"';
}

export function planQuery(query, title) {
  const phrase = query.trim().match(/^(?:"(.+)"|«(.+)»|“(.+)”)$/s)?.slice(1).find(Boolean);
  const tokens = words(phrase ?? query);
  if (!tokens.length) return null;
  const intent = describe(tokens, title);
  // Все операторы создаются здесь. Символы пользователя попадают только
  // внутрь литералов MATCH, а всё выражение передаётся параметром SQL.
  const roots = intent.terms.flatMap(term => families.find(forms => forms[0] === term) ?? [term]);
  const terms = roots.length ? roots : tokens.filter(token => !title.includes(token));
  if (!terms.length && !phrase) return null;
  const match = phrase ? literal(phrase.replaceAll("\0", " ")) : [...new Set(terms)].map(term =>
    literal(term) + (/^[а-яё]{4,}$/.test(term) || families.some(forms => forms.includes(term)) ? "*" : "")
  ).join(" OR ");
  return { ...intent, title, match, exact: tokens.join(" ") };
}

function sameSubject(plan, tokens) {
  const roots = tokens.map(stem);
  return plan.terms.length > 0 && plan.terms.every(term => roots.includes(term));
}

export function sameQuestion(plan, text) {
  const tokens = words(text);
  if (!text.includes("?") && !/^(?:когда|где|куда|откуда|кто|как|сколько|что|како[йе])$/.test(tokens[0])) {
    return false;
  }
  const candidate = describe(tokens, plan.title);
  return plan.kind === candidate.kind && (plan.kind === "origin" || sameSubject(plan, tokens));
}

const day = /^(?:вчера|сегодня|завтра|послезавтра|позавчера|понедельник|вторник|сред[ау]|четверг|пятниц[ау]|суббот[ау]|воскресенье)$/;
const month = /^(?:январ[ьяе]|феврал[ьяе]|март[ае]?|апрел[ьяе]|ма[йяе]|ию[нл][ьяе]|август[ае]?|сентябр[ьяе]|октябр[ьяе]|ноябр[ьяе]|декабр[ьяе])$/;
const timePart = /^(?:\d+|в|во|к|с|на|до|после|через|около|примерно|утра|вечера|дня|дней|час|часа|часов|минут|года?|году|начале|конце|середине|утром|вечером|днем|днём)$/;

function dateWord(token) {
  return day.test(token) || month.test(token) || /^\d{4}$/.test(token);
}

function hasTime(tokens, text, same) {
  const concrete = tokens.some(dateWord)
    || /\d{1,2}[.:/-]\d{1,2}|(?:^| )в \d{1,2}(?: |$)|через \d+ (?:дн|час|мин)/.test(text);
  return concrete && (same || tokens.every(token => timePart.test(token) || dateWord(token)));
}

function shortPlace(text) {
  const place = text.trim().match(/^(?:я )?(?:родом )?(?:из|в|во|на|под|около) (.+)$/iu)?.[1];
  if (!place) return false;
  const parts = place.match(/[\p{L}\p{N}-]+/gu) ?? [];
  if (!parts.length || parts.some(part => dateWord(part.toLowerCase()) || /\d/.test(part))) return false;
  const region = /^(?:кра[яе]|област[ьи]|район[ае]|республик[ие]|регион[ае]|город[ае]|деревн[ие])$/;
  return parts.length === 1 || parts.every(part => /^\p{Lu}/u.test(part) || region.test(part));
}

export function answers(plan, text, linked) {
  const tokens = words(text);
  const line = tokens.join(" ");
  if (text.includes("?") || /(?:^| )(не знаю|не помню|может быть|наверное|кажется)(?: |$)/.test(line)) {
    return false;
  }
  // Самостоятельная цитата должна указывать предмет. Краткое уточнение
  // без него допустимо только по подтверждённой связи с вопросом.
  if (plan.kind === "origin") {
    return (linked || /^(?:я )?(?:родом )?из /.test(line)) && shortPlace(text)
      || /^(?:я )?(?:родил(?:ся|ась)|вырос(?:ла)?) (?:в|на|под|из) \p{L}+/u.test(line);
  }
  const same = sameSubject(plan, tokens);
  if (!same && !linked) return false;
  if (plan.kind === "time") return hasTime(tokens, text.toLowerCase(), same);
  if (plan.kind === "amount") return /\d/.test(line) && (same || /^\d/.test(line));
  if (plan.kind === "place") {
    if (!same) return shortPlace(text);
    return tokens.some((token, i) => i && /^(?:в|во|на|под|из|около)$/.test(tokens[i - 1])
      && !dateWord(token) && /^\p{L}/u.test(token));
  }
  return same && (line.startsWith("я ") || line.startsWith("у меня ")
    || families.some(forms => forms.some(form => line.startsWith(form))));
}

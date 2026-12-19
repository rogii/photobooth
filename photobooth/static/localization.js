// Copyright (C) 2026 Jonas Brehmer

const boothLanguage = document.documentElement.lang;
const boothCatalog = JSON.parse(document.getElementById("booth-catalog").textContent);
const boothMessages = boothCatalog.messages || {};
const boothPlurals = new Intl.PluralRules(boothLanguage);

function formatBoothMessage(message, values) {
  return message.replace(/\{(\w+)\}/g, (placeholder, key) =>
    Object.hasOwn(values, key) ? values[key] : placeholder);
}

function t(message, values = {}) {
  const template = Object.hasOwn(boothMessages, message) ? boothMessages[message] : message;
  return formatBoothMessage(template, values);
}

function boothPlural(singular, plural, count) {
  const category = boothPlurals.select(count);
  const translations = boothCatalog.plurals?.[singular];
  const template = translations?.[category] || translations?.other || (count === 1 ? singular : plural);
  return formatBoothMessage(template, { count: count.toLocaleString(boothLanguage) });
}

const boothMessagePatterns = Object.keys(boothCatalog.patterns || {}).map((message) => {
  const fields = [];
  const pattern = message.split(/(\{\w+\})/).map((part, index) => {
    if (index % 2 === 0) return part.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
    fields.push(part.slice(1, -1));
    return "(.+?)";
  }).join("");
  return { expression: new RegExp(`^${pattern}$`, "su"), fields, message };
});

function boothMessage(message) {
  if (!message) return "";
  if (Object.hasOwn(boothMessages, message)) return boothMessages[message];
  for (const { expression, fields, message: key } of boothMessagePatterns) {
    const match = expression.exec(message);
    if (!match) continue;
    const values = Object.fromEntries(fields.map((field, index) => [field, match[index + 1]]));
    if (values.detail) values.detail = boothMessage(values.detail);
    return formatBoothMessage(boothCatalog.patterns[key], values);
  }
  return message;
}

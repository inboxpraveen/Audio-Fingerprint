/* The API page: turns openapi.json into something to read. */
(async () => {
  "use strict";
  const main = document.getElementById("operations");
  const el = (tag, cls, text) => { const e = document.createElement(tag); if (cls) e.className = cls; if (text !== undefined) e.textContent = text; return e; };

  let api;
  try {
    const res = await fetch("/api/v1/openapi.json");
    if (!res.ok) throw new Error("HTTP " + res.status);
    api = await res.json();
  } catch (e) {
    main.append(el("p", "notice err", "Could not load the API description: " + e.message));
    return;
  }
  const locked = api.security.length > 0;
  const schemas = api.components.schemas;
  const resolve = (s) => (s && s.$ref ? schemas[s.$ref.split("/").pop()] : s) || {};
  const typeOf = (s) => {
    if (s.$ref) return s.$ref.split("/").pop();
    if (s.type === "array") return "list of " + typeOf(s.items || {});
    if (s.format === "binary") return "file";
    return s.enum ? s.enum.join(" or ") : s.type || "any";
  };

  function table(rows) {
    const t = el("table");
    rows.forEach(([name, schema, required, text]) => {
      const tr = t.insertRow();
      tr.insertCell().textContent = name;
      const about = [typeOf(schema) + (required ? ", required" : ""), schema.default !== undefined ? "default " + schema.default : "", text || schema.description || ""];
      tr.insertCell().textContent = about.filter(Boolean).join(". ");
    });
    return t;
  }
  const fields = (schema) => Object.entries(resolve(schema).properties || {}).map(([name, s]) => [name, s, (resolve(schema).required || []).includes(name)]);

  function example(method, path, op) {
    const line = ["curl"];
    if (method !== "get") line.push("-X " + method.toUpperCase());
    if (locked && !op.security) line.push('-H "X-API-Key: $AUDIOFP_API_KEY"');
    const content = op.requestBody ? op.requestBody.content : {};
    if (content["multipart/form-data"]) line.push("-F audio=@clip.wav");
    if (content["application/json"]) {
      const body = {};
      fields(content["application/json"].schema).forEach(([name, s, required]) => { if (required) body[name] = s.type === "array" ? ["..."] : "..."; });
      line.push("-H 'Content-Type: application/json'", "-d '" + JSON.stringify(body) + "'");
    }
    line.push('"' + location.origin + "/api/v1" + path.replace(/\{(\w+)\}/g, (_, name) => name.toUpperCase()) + '"');
    return line.join(" ");
  }

  if (locked) main.append(el("p", "notice", "This server needs an API key. Send it as the X-API-Key header or as a bearer token."));

  api.tags.forEach(({ name: tag }) => {
    const operations = [];
    Object.entries(api.paths).forEach(([path, methods]) => Object.entries(methods).forEach(([method, op]) => { if (op.tags.includes(tag)) operations.push([method, path, op]); }));
    if (!operations.length) return;
    main.append(el("h2", "", tag));
    if (tag === "Deprecated") main.append(el("p", "muted", "Paths from AudioFP 1. They still work. Use the ones above in new code."));
    operations.forEach(([method, path, op]) => {
      const box = el("details", "op"), head = el("summary"), body = el("div", "op-body");
      head.append(el("span", "op-method", method.toUpperCase()), el("span", "op-path", path), el("span", "op-summary", op.summary));
      if (op.description) body.append(el("p", "", op.description.replace(/`/g, "")));
      if (op.parameters && op.parameters.length) body.append(el("h4", "", "Parameters"), table(op.parameters.map((p) => [p.name, p.schema, p.required, p.description])));
      Object.entries(op.requestBody ? op.requestBody.content : {}).forEach(([type, c]) => body.append(el("h4", "", type === "application/json" ? "JSON body" : "Form fields"), table(fields(c.schema))));
      body.append(el("h4", "", "Example"), el("pre", "", example(method, path, op)));
      body.append(el("h4", "", "Answers"));
      const answers = el("table");
      Object.entries(op.responses).forEach(([status, r]) => {
        const tr = answers.insertRow();
        tr.insertCell().textContent = status;
        const c = r.content && r.content["application/json"], ref = c && c.schema.$ref ? c.schema.$ref.split("/").pop() : "";
        const cell = tr.insertCell();
        cell.textContent = r.description + (ref ? ". " : "");
        if (ref) { const a = el("a", "", ref); a.href = "#" + ref; cell.append(a); }
      });
      body.append(answers);
      box.append(head, body);
      main.append(box);
    });
  });

  main.append(el("h2", "", "Objects"));
  Object.entries(schemas).forEach(([name, schema]) => {
    const box = el("details", "op"), head = el("summary"), body = el("div", "op-body");
    box.id = name;
    head.append(el("span", "op-path", name));
    body.append(table(fields(schema)));
    box.append(head, body);
    main.append(box);
  });
  const open = () => { const target = location.hash && document.getElementById(location.hash.slice(1)); if (target) { target.open = true; target.scrollIntoView(); } };
  window.addEventListener("hashchange", open);
  open();
})();

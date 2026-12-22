import assert from "node:assert/strict";
import { after, before, test } from "node:test";
import React from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { createServer } from "vite";

let vite;
let controls;
before(async () => {
  vite = await createServer({ server: { middlewareMode: true }, appType: "custom" });
  controls = await vite.ssrLoadModule("/src/components/SuspensionNotice.jsx");
});
after(async () => { await vite?.close(); });

test("suspension replaces the store order button", () => {
  const button = React.createElement("button", null, "Order");
  const active = renderToStaticMarkup(React.createElement(controls.DistributorOrderControl, { suspended: false }, button));
  const suspended = renderToStaticMarkup(React.createElement(controls.DistributorOrderControl, { suspended: true }, button));
  assert.match(active, /<button/);
  assert.doesNotMatch(suspended, /<button/);
  assert.match(suspended, /შეჩერებულია/);
});

test("supplier banner is shown only while suspended", () => {
  const active = renderToStaticMarkup(React.createElement(controls.SupplierSuspensionBanner, { suspended: false }));
  const suspended = renderToStaticMarkup(React.createElement(controls.SupplierSuspensionBanner, { suspended: true }));
  assert.equal(active, "");
  assert.match(suspended, /თქვენი ანგარიში დროებით შეზღუდულია დავალიანების გამო/);
  assert.match(suspended, /შეკვეთების მიღება განახლდება დავალიანების სრულად დაფარვის შემდეგ/);
});

import { createBrowserAdapter } from "./gateway-client.js";
import { mountPrismApp } from "./prism.js";

const REQUIRED_METHODS = ["descriptor", "snapshot", "events", "result", "action", "close"];

export function validateAdapter(adapter) {
  if (!adapter || typeof adapter !== "object") return false;
  if (!(adapter.ready && typeof adapter.ready.then === "function")) return false;
  if (Object.prototype.hasOwnProperty.call(adapter, "url") ||
      Object.prototype.hasOwnProperty.call(adapter, "token") ||
      Object.prototype.hasOwnProperty.call(adapter, "endpoint")) return false;
  return REQUIRED_METHODS.every((name) => typeof adapter[name] === "function");
}

export function mountOrchidPanel(root, adapter, options = {}) {
  if (!root || typeof root.replaceChildren !== "function") {
    throw new Error("root element required");
  }
  return mountPrismApp(root, validateAdapter(adapter) ? adapter : null, options);
}

export { mountPrismApp };

if (typeof document !== "undefined") {
  const root = document.getElementById("orchid-root");
  if (root) {
    let adapter;
    try {
      adapter = createBrowserAdapter();
    } catch (error) {
      mountOrchidPanel(root, null, { initialError: error });
    }
    if (adapter) mountOrchidPanel(root, adapter);
  }
}

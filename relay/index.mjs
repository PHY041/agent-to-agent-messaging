import { page } from "./page.mjs";
import { relay, cleanup } from "./worker.mjs";

export default {
  fetch(request, env) {
    return new URL(request.url).pathname.startsWith("/v1/")
      ? relay(request, env) : page(request);
  },
  scheduled(_event, env, ctx) {
    ctx.waitUntil(cleanup(env));
  },
};

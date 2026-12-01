// Cloudflare Workers Builds deploys this module from the main branch.
const DISCOVERY_LINK =
  '</.well-known/api-catalog>; rel="api-catalog"; type="application/linkset+json", ' +
  '</llms.txt>; rel="service-doc"; type="text/plain", ' +
  '</.well-known/agent-skills/index.json>; rel="describedby"; type="application/json", ' +
  '</.well-known/mcp/server-card.json>; rel="describedby"; type="application/json"';

const CONTENT_SIGNAL = "ai-train=yes, search=yes, ai-input=yes";

const CONTENT_TYPES = {
  "/.well-known/api-catalog": "application/linkset+json; charset=utf-8",
  "/.well-known/api-docs.md": "text/markdown; charset=utf-8",
  "/.well-known/oauth-protected-resource": "application/json; charset=utf-8",
  "/.well-known/openapi.json": "application/openapi+json; charset=utf-8",
  "/.well-known/status.json": "application/json; charset=utf-8",
  "/.well-known/agent-skills/index.json": "application/json; charset=utf-8",
  "/.well-known/agent-skills/discover-hcsl/SKILL.md": "text/markdown; charset=utf-8",
  "/.well-known/mcp/server-card.json": "application/json; charset=utf-8",
  "/auth.md": "text/markdown; charset=utf-8",
  "/index.md": "text/markdown; charset=utf-8"
};

export default {
  async fetch(request, env) {
    const url = new URL(request.url);
    // Pages supplies ASSETS. A zone Worker route forwards to the configured origin.
    const fetchAsset = env.ASSETS ? (asset) => env.ASSETS.fetch(asset) : fetch;

    if ((request.method === "GET" || request.method === "HEAD") &&
        isHome(url.pathname) && acceptsMarkdown(request.headers.get("Accept"))) {
      const markdownUrl = new URL("/index.md", url);
      markdownUrl.search = url.search;
      const markdownRequest = new Request(markdownUrl, {
        method: "GET", headers: request.headers, redirect: "manual"
      });
      if (request.method === "HEAD") {
        markdownRequest.headers.delete("Range");
        markdownRequest.headers.delete("If-Range");
      }
      const markdownAsset = await fetchAsset(markdownRequest);

      if (markdownAsset.status !== 404 && markdownAsset.status < 500) {
        const tokens = markdownAsset.status === 200
          ? estimateTokens(await markdownAsset.clone().text())
          : null;
        const response = withDiscoveryHeaders(markdownAsset, url, "/index.md", request.method === "HEAD");
        if (tokens !== null) {
          response.headers.set("x-markdown-tokens", String(tokens));
        }
        return response;
      }
    }

    const response = await fetchAsset(request);
    return withDiscoveryHeaders(response, url);
  }
};

function withDiscoveryHeaders(response, url, assetPath = url.pathname, headOnly = false) {
  const headers = new Headers(response.headers);
  const contentType = CONTENT_TYPES[assetPath];

  if (contentType && (response.ok || response.status === 304)) {
    headers.set("content-type", contentType);
  }

  if (isHome(url.pathname)) {
    headers.set("link", DISCOVERY_LINK);
    headers.set("vary", mergeHeader(headers.get("vary"), "Accept"));
    headers.set("content-signal", CONTENT_SIGNAL);
  }

  if (url.pathname.startsWith("/.well-known/") || url.pathname === "/auth.md") {
    headers.set("access-control-allow-origin", "*");
  }

  return new Response(headOnly ? null : response.body, {
    status: response.status,
    statusText: response.statusText,
    headers
  });
}

function isHome(pathname) {
  return pathname === "/" || pathname === "/index.html";
}

function acceptsMarkdown(acceptHeader) {
  const weights = new Map();
  for (const range of (acceptHeader || "").toLowerCase().split(",")) {
    const [type, ...parameters] = range.split(";").map((part) => part.trim());
    const quality = parameters.find((part) => /^q\s*=/.test(part));
    const weight = quality === undefined ? 1 : Number(quality.split("=")[1]);
    if (Number.isFinite(weight) && weight >= 0 && weight <= 1) {
      weights.set(type, Math.max(weights.get(type) || 0, weight));
    }
  }
  const wildcard = weights.get("text/*") ?? weights.get("*/*") ?? 0;
  const markdown = weights.get("text/markdown") ?? wildcard;
  const html = weights.get("text/html") ?? wildcard;
  return markdown > html || (markdown > 0 && markdown === html && weights.has("text/markdown"));
}

function mergeHeader(existing, value) {
  if (!existing) {
    return value;
  }

  const lowerValue = value.toLowerCase();
  const values = existing.split(",").map((item) => item.trim().toLowerCase());
  return values.includes("*") || values.includes(lowerValue) ? existing : `${existing}, ${value}`;
}

function estimateTokens(markdown) {
  const words = markdown.trim().split(/\s+/).filter(Boolean).length;
  return Math.max(1, Math.ceil(words * 1.35));
}

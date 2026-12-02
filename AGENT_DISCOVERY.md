# HCSL Agent Discovery Deployment Notes

These notes confirm which agent-readiness items are handled by repository files and which require Cloudflare or DNS configuration outside GitHub Pages.

## Repository Files Added

- `_headers`: Cloudflare Pages custom headers, including the homepage `Link` response header.
- `_worker.js` negotiates the homepage format and adds discovery headers for the production Cloudflare Worker.
- `wrangler.jsonc` configures the production Worker and its JavaScript entry point.
- `index.md`: Markdown representation of the homepage for agents.
- `webmcp.js`: Browser WebMCP tool registration for the homepage.
- `auth.md`: Agent registration guidance for the public site.
- `.well-known/api-catalog`: RFC 9727 API catalog linkset.
- `.well-known/openapi.json`: OpenAPI description of public discovery endpoints.
- `.well-known/oauth-protected-resource`: OAuth protected resource metadata for public resources.
- `.well-known/mcp/server-card.json`: MCP server card for browser-exposed WebMCP tools.
- `.well-known/agent-skills/index.json`: Agent Skills discovery index.
- `.well-known/agent-skills/discover-hcsl/SKILL.md`: HCSL discovery skill.

## Confirmed Hashes

- `.well-known/agent-skills/discover-hcsl/SKILL.md`: `sha256:2fcc3a1288176f3c9d5061b7077b670688dfe2145dc53b941b6889b84c9dff68`
- `.well-known/agent-skills/index.json`: `sha256:d983417dcaf950de2c8f7dc8e62dcd8386ec32c53f5a9921e9f775fe45a3b8da`
- `.well-known/mcp/server-card.json`: `sha256:68cd199f8eec61dc2f47310a54088d14ded5cee8d413851fa2fc2568cb7668f5`
- `.well-known/api-catalog`: `sha256:9e749611d873d738fdf3bcbb3004f173c4e75a073a7e79f663b9cb82761cb39a`

## Cloudflare Requirements

GitHub Pages does not honor `_headers` and cannot perform content negotiation by itself. To make the headers and Markdown negotiation active, use one of these deployment paths:

1. Deploy this repository with Cloudflare Pages. Cloudflare Pages will use `_headers`, and `_worker.js` will return `text/markdown` for homepage requests that send `Accept: text/markdown`.
2. If `www.hcsl.com` remains on GitHub Pages behind Cloudflare, configure a Cloudflare Worker route for `https://www.hcsl.com/*` using the same logic as `_worker.js`, or configure Cloudflare Transform Rules for the `Link` header and enable Markdown for Agents in Cloudflare.

### Production deployment from GitHub

The production Worker, `hcsl-agent-discovery`, serves `www.hcsl.com/*` and `hcsl.com/*` in front of GitHub Pages. It forwards asset requests to the origin and adds discovery headers to homepage responses.

1. In **Workers & Pages**, select the existing **hcsl-agent-discovery** Worker. Under **Settings > Builds**, connect `Heracleitos/Heracleitos.github.io` and select `main` as the production branch.
2. Use the repository root as the build directory, leave the build command empty, and use `npx wrangler deploy` as the deploy command. Wrangler reads `wrangler.jsonc` and deploys `_worker.js`.
3. Under **Build watch paths**, set the include list to `_worker.js` and `wrangler.jsonc`. Push changes to either file on `main` to trigger a production deployment.
4. To verify a release, check the build for the GitHub commit in Cloudflare, confirm its version is active in **Deployments**, and run the homepage checks below.

After each successful GitHub Pages deployment from `main`, the **Verify public files after Pages deployment** workflow purges the entire `hcsl.com` Cloudflare cache. The first verification checks all published files. Later runs check the live URLs for files added, modified, renamed, or deleted since the last successful verification. If a newer deployment is already live, its check covers the combined changes. Open the workflow run in **Actions** to see the result and any failing URLs.

The same workflow then checks internal links across the whole live site, including image links, section anchors, and links inside PDFs, Mathematica notebooks, and ZIP downloads. This check uses ordinary GET requests after the deployment’s single cache purge. A failure reports the source page or download, the destination, and the reason.

If the site is on a Pro or Business plan, Cloudflare's native Markdown for Agents can be enabled instead:

1. In Cloudflare, open the `hcsl.com` zone.
2. Go to **AI Crawl Control**.
3. Enable **Markdown for Agents**.

Then add the homepage `Link` header with a Response Header Transform Rule:

1. Go to **Rules** > **Overview**.
2. Select **Create rule** > **Response Header Transform Rule**.
3. Use this expression:

```text
(http.host in {"www.hcsl.com" "hcsl.com"} and http.request.uri.path in {"/" "/index.html"})
```

4. Use **Set static** for header name `Link` with this value:

```http
</.well-known/api-catalog>; rel="api-catalog"; type="application/linkset+json", </llms.txt>; rel="service-doc"; type="text/plain", </.well-known/agent-skills/index.json>; rel="describedby"; type="application/json", </.well-known/mcp/server-card.json>; rel="describedby"; type="application/json"
```

5. Add another static response header named `Vary` with value `Accept`.
6. Deploy the rule.

Expected homepage `Link` header:

```http
Link: </.well-known/api-catalog>; rel="api-catalog"; type="application/linkset+json", </llms.txt>; rel="service-doc"; type="text/plain", </.well-known/agent-skills/index.json>; rel="describedby"; type="application/json", </.well-known/mcp/server-card.json>; rel="describedby"; type="application/json"
```

Expected Markdown negotiation check:

```powershell
curl.exe -I https://www.hcsl.com/ -H "Accept: text/markdown"
```

The response should include:

```http
Content-Type: text/markdown; charset=utf-8
Vary: Accept
x-markdown-tokens: <number>
```

## DNS-AID Requirements

DNS-AID records must be published in the authoritative DNS zone, not in this repository. Enable DNSSEC for the public zone before relying on DNS-AID for authenticated discovery.

Use `hcsl.com` as the organizational domain. If a scanner tests the exact web host, also publish the `www.hcsl.com` variants.

Preferred DNS-AID style if the DNS provider accepts the provisional `endpoint` and `cap-sha256` parameters:

```zone
_index._agents.hcsl.com. 3600 IN SVCB 1 www.hcsl.com. alpn="h2" port=443 endpoint="/.well-known/agent-skills/index.json" cap-sha256="2YNBfcr5UN4sj33I5i3Ng4bsMsU_Wpkh6fd1_kWjuNo"
_mcp._agents.hcsl.com.   3600 IN SVCB 1 www.hcsl.com. alpn="mcp,h2" port=443 endpoint="/.well-known/mcp/server-card.json" cap-sha256="aM0Zn47sYdwvRzEKVAiNFN7VzujUE4UfovwlaMt2aPU"
_a2a._agents.hcsl.com.   3600 IN SVCB 1 www.hcsl.com. alpn="a2a,h2" port=443 endpoint="/.well-known/api-catalog" cap-sha256="nnSWEdhz1zj987y7MATxc8TnWgc6fnn2Y7nLgnYcs5o"
```

RFC 9460-compatible private-key presentation if the DNS provider rejects provisional parameter names:

```zone
_index._agents.hcsl.com. 3600 IN SVCB 1 www.hcsl.com. alpn="h2" port=443 key65000="/.well-known/agent-skills/index.json" key65001="2YNBfcr5UN4sj33I5i3Ng4bsMsU_Wpkh6fd1_kWjuNo"
_mcp._agents.hcsl.com.   3600 IN SVCB 1 www.hcsl.com. alpn="mcp,h2" port=443 key65000="/.well-known/mcp/server-card.json" key65001="aM0Zn47sYdwvRzEKVAiNFN7VzujUE4UfovwlaMt2aPU"
_a2a._agents.hcsl.com.   3600 IN SVCB 1 www.hcsl.com. alpn="a2a,h2" port=443 key65000="/.well-known/api-catalog" key65001="nnSWEdhz1zj987y7MATxc8TnWgc6fnn2Y7nLgnYcs5o"
```

Optional exact-host variants:

```zone
_index._agents.www.hcsl.com. 3600 IN SVCB 1 www.hcsl.com. alpn="h2" port=443 endpoint="/.well-known/agent-skills/index.json" cap-sha256="2YNBfcr5UN4sj33I5i3Ng4bsMsU_Wpkh6fd1_kWjuNo"
_mcp._agents.www.hcsl.com.   3600 IN SVCB 1 www.hcsl.com. alpn="mcp,h2" port=443 endpoint="/.well-known/mcp/server-card.json" cap-sha256="aM0Zn47sYdwvRzEKVAiNFN7VzujUE4UfovwlaMt2aPU"
_a2a._agents.www.hcsl.com.   3600 IN SVCB 1 www.hcsl.com. alpn="a2a,h2" port=443 endpoint="/.well-known/api-catalog" cap-sha256="nnSWEdhz1zj987y7MATxc8TnWgc6fnn2Y7nLgnYcs5o"
```

Confirm after publication:

```powershell
Resolve-DnsName -Type SVCB _index._agents.hcsl.com
Resolve-DnsName -Type SVCB _mcp._agents.hcsl.com
Resolve-DnsName -Type SVCB _a2a._agents.hcsl.com
```

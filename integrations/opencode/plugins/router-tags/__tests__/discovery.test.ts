import { describe, expect, it, vi } from "vitest"
import {
  DEFAULT_API_KEY_ENV,
  DEFAULT_BASE_URL,
  DEFAULT_REFRESH_SECONDS,
  DEFAULT_TIMEOUT_MS,
  PRESET_ORDER,
  RouterDiscovery,
  UNKNOWN_CONTEXT,
  UNKNOWN_OUTPUT,
  buildModels,
  buildRouterCatalog,
  fetchRouterInventory,
  formatRouterBadge,
  normalizeDataPolicy,
  gatewayEndpoints,
  inventorySignature,
  modelKind,
  parseRouterOptions,
  resolveApiKey,
  safeModelID,
  toModelInfo,
  type FetchLike,
  type RouterModelEntry,
} from "../discovery.js"

const PROVIDER = "router"

function response(body: unknown, status = 200): { ok: boolean; status: number; json(): Promise<unknown> } {
  return { ok: status >= 200 && status < 300, status, json: async () => body }
}

function preset(name: string, extra: Record<string, unknown> = {}): RouterModelEntry {
  return {
    id: name,
    object: "model",
    owned_by: "router",
    router: {
      kind: "preset",
      source: "preset",
      preset: name,
      available: true,
      tools: true,
      ...extra,
    },
  }
}

function canonical(id: string, extra: Record<string, unknown> = {}): RouterModelEntry {
  return {
    id,
    object: "model",
    owned_by: "router",
    router: {
      kind: "canonical",
      source: "canonical",
      canonical: id,
      available: true,
      tools: true,
      context: 200_000,
      output: 64_000,
      cost_in: 1.5,
      cost_out: 6,
      ...extra,
    },
  }
}

function alias(id: string, extra: Record<string, unknown> = {}): RouterModelEntry {
  return {
    id,
    object: "model",
    owned_by: "router",
    router: {
      kind: "alias",
      source: "alias",
      canonical: "deepseek-v4",
      ...extra,
    },
  }
}

describe("parseRouterOptions", () => {
  it("uses documented defaults for missing or invalid input", () => {
    expect(parseRouterOptions(undefined)).toEqual({
      providerID: "router",
      baseURL: DEFAULT_BASE_URL,
      apiKey: undefined,
      apiKeyEnv: DEFAULT_API_KEY_ENV,
      includeAliases: false,
      refreshSeconds: DEFAULT_REFRESH_SECONDS,
      timeoutMs: DEFAULT_TIMEOUT_MS,
      sort: "recommended",
      order: [],
      labels: { cost: true, context: true, dataPolicy: true },
      hideTraining: false,
    })
    expect(parseRouterOptions({ providerID: "bad id", baseURL: "ftp://x", timeoutMs: 1 })).toMatchObject({
      providerID: "router",
      baseURL: DEFAULT_BASE_URL,
      timeoutMs: 500,
    })
  })

  it("accepts overrides and clamps numeric ranges", () => {
    expect(
      parseRouterOptions({
        providerID: "acme.router-1",
        baseURL: "https://gateway.example/base/",
        apiKey: " sk-test ",
        apiKeyEnv: "ACME_TOKEN",
        includeAliases: true,
        refreshSeconds: 0,
        timeoutMs: 999_999,
      }),
    ).toEqual({
      providerID: "acme.router-1",
      baseURL: "https://gateway.example/base/",
      apiKey: "sk-test",
      apiKeyEnv: "ACME_TOKEN",
      includeAliases: true,
      refreshSeconds: 0,
      timeoutMs: 60_000,
      sort: "recommended",
      order: [],
      labels: { cost: true, context: true, dataPolicy: true },
      hideTraining: false,
    })
    expect(parseRouterOptions({ includeAliases: "true" }).includeAliases).toBe(false)
  })

  it("parses sorting, pinning, labels and the no-training switch", () => {
    const options = parseRouterOptions({
      sort: "cost",
      order: ["high", " ", "low"],
      labels: { cost: false, context: true, dataPolicy: "yes" },
      hideTraining: true,
    })
    expect(options.sort).toBe("cost")
    expect(options.order).toEqual(["high", "low"])
    expect(options.labels).toEqual({ cost: false, context: true, dataPolicy: true })
    expect(options.hideTraining).toBe(true)
    expect(parseRouterOptions({ sort: "sideways" }).sort).toBe("recommended")
    expect(parseRouterOptions({ hideTraining: "true" }).hideTraining).toBe(false)
  })
})

describe("gatewayEndpoints", () => {
  it("derives /v1/models and the API base from common user inputs", () => {
    expect(gatewayEndpoints("https://tracker.example")).toEqual({
      modelsURL: "https://tracker.example/v1/models",
      apiBaseURL: "https://tracker.example/v1",
    })
    expect(gatewayEndpoints("https://tracker.example/")).toEqual({
      modelsURL: "https://tracker.example/v1/models",
      apiBaseURL: "https://tracker.example/v1",
    })
    expect(gatewayEndpoints("https://tracker.example/v1")).toEqual({
      modelsURL: "https://tracker.example/v1/models",
      apiBaseURL: "https://tracker.example/v1",
    })
    expect(gatewayEndpoints("https://tracker.example/v1/models")).toEqual({
      modelsURL: "https://tracker.example/v1/models",
      apiBaseURL: "https://tracker.example/v1",
    })
  })
})

describe("resolveApiKey", () => {
  it("prefers the literal option and falls back to the configured environment name", () => {
    expect(resolveApiKey({ apiKey: "literal", apiKeyEnv: "X" }, { X: "env" })).toBe("literal")
    expect(resolveApiKey({ apiKeyEnv: "X" }, { X: "env" })).toBe("env")
    expect(resolveApiKey({ apiKeyEnv: "X" }, {})).toBeUndefined()
  })
})

describe("safeModelID", () => {
  it("removes provider slashes and keeps IDs unambiguous", () => {
    const used = new Set<string>()
    expect(safeModelID("low", used)).toBe("low")
    expect(safeModelID("openrouter/deepseek/v4", used)).toBe("openrouter--deepseek--v4")
    expect(safeModelID("openrouter--deepseek--v4", used)).toBe("openrouter--deepseek--v4--2")
    expect(safeModelID("  ", used)).toBe("model")
  })
})

describe("modelKind", () => {
  it("trusts declared kinds and infers otherwise", () => {
    expect(modelKind(preset("low"))).toBe("preset")
    expect(modelKind(canonical("deepseek-v4"))).toBe("canonical")
    expect(modelKind(alias("openrouter/deepseek-v4"))).toBe("alias")
    expect(modelKind({ id: "medium" })).toBe("preset")
    expect(modelKind({ id: "mystery" })).toBe("canonical")
  })
})

describe("toModelInfo", () => {
  it("maps a preset with limits, capabilities and cost", () => {
    const model = toModelInfo(
      preset("coder", { context: 131_072, output: 32_768, cost_in: 1, cost_out: 2 }),
      PROVIDER,
    )
    expect(model.id).toBe("coder")
    expect(model.modelID).toBe("coder")
    expect(model.providerID).toBe(PROVIDER)
    expect(model.name).toBe("Router Coder (<=$2/1M) · 131k")
    expect(model.type).toBe("chat")
    expect(model.capabilities.tools).toBe(true)
    expect(model.capabilities.input).toEqual(["text"])
    expect(model.limit).toEqual({ context: 131_072, output: 32_768 })
    expect(model.cost).toHaveLength(1)
    expect(model.cost[0].input).toBe(1)
    expect(model.cost[0].output).toBe(2)
    expect(model.enabled).toBe(true)
  })

  it("exposes reasoning levels as OpenCode variants", () => {
    const presetModel = toModelInfo(preset("coder"), PROVIDER)
    expect(presetModel.variants.map((item) => String(item.id))).toEqual([
      "minimal",
      "low",
      "medium",
      "high",
      "xhigh",
    ])
    expect(presetModel.variants[4].settings).toEqual({ reasoningEffort: "xhigh" })

    const reasoning = toModelInfo(canonical("deepseek-v4", { efforts: ["low", "high"] }), PROVIDER)
    expect(reasoning.variants.map((item) => String(item.id))).toEqual(["low", "high"])

    expect(toModelInfo(canonical("plain", { efforts: [] }), PROVIDER).variants).toEqual([])
    expect(toModelInfo(canonical("unknown"), PROVIDER).variants).toEqual([])
  })

  it("keeps the free coding router on a conservative window until the gateway advertises one", () => {
    const model = toModelInfo(preset("free-coding-router"), PROVIDER)
    expect(model.limit).toEqual({ context: UNKNOWN_CONTEXT, output: UNKNOWN_OUTPUT })
    expect(model.name).toContain("8k")
  })

  it("does not let a gateway null context fall back to the preset default", () => {
    // An explicit null means "do not fabricate a window": falling through to
    // 131k would make OpenCode skip compaction and get rejected by the router.
    const model = toModelInfo(
      preset("free-coding-router", { context: null, output: null }),
      PROVIDER,
    )
    expect(model.limit).toEqual({ context: UNKNOWN_CONTEXT, output: UNKNOWN_OUTPUT })
    const canon = toModelInfo(canonical("deepseek-v4", { context: "unknown" }), PROVIDER)
    expect(canon.limit.context).toBe(UNKNOWN_CONTEXT)
  })

  it("advertises the gateway-provided window when present", () => {
    const model = toModelInfo(
      preset("free-coding-router", { context: 32_000, output: 8_192 }),
      PROVIDER,
    )
    expect(model.limit).toEqual({ context: 32_000, output: 8_192 })
  })

  it("advertises the configured floor when the gateway reports one", () => {
    const model = toModelInfo(preset("coder"), PROVIDER)
    expect(model.limit).toEqual({ context: 131_072, output: 32_768 })
  })

  it("prefers the gateway effort list for a preset and ignores unknown levels", () => {
    const model = toModelInfo(preset("low", { efforts: ["low", "medium", "bogus"] }), PROVIDER)
    expect(model.variants.map((item) => String(item.id))).toEqual(["low", "medium"])
  })

  it("uses the exact gateway ID as modelID while keeping a safe selectable id", () => {    const used = new Set<string>()
    const model = toModelInfo(alias("openrouter/deepseek-v4"), PROVIDER, used)
    expect(model.id).toBe("openrouter--deepseek-v4")
    expect(model.modelID).toBe("openrouter/deepseek-v4")
    expect(model.name).toBe("openrouter/deepseek-v4 · 200k")
    expect(model.family).toBe("deepseek-v4")
  })

  it("marks unavailable models disabled and maps image/native modalities", () => {
    const model = toModelInfo(
      canonical("flux-image", {
        available: false,
        type: "image",
        image: true,
        tools: false,
        modalities: { input: ["text", "image"], output: ["image"] },
      }),
      PROVIDER,
    )
    expect(model.enabled).toBe(false)
    expect(model.type).toBe("image")
    expect(model.capabilities.tools).toBe(false)
    expect(model.capabilities.input).toEqual(["text", "image"])
    expect(model.capabilities.output).toEqual(["image"])
  })

  it("honours explicit disabled flags and deprecated status", () => {
    const model = toModelInfo(canonical("old-model", { disabled: true, status: "deprecated" }), PROVIDER)
    expect(model.enabled).toBe(false)
    expect(model.status).toBe("deprecated")
  })

  it("appends cost, context and data-policy labels and can hide them", () => {
    const labelled = toModelInfo(
      canonical("deepseek-v4", { cost_in: 0, cost_out: 0, trains_on_data: "no" }),
      PROVIDER,
    )
    expect(labelled.name).toBe("deepseek-v4 · free · 200k · no-train")
    const train = toModelInfo(canonical("other", { trains_on_data: "yes" }), PROVIDER)
    expect(train.name).toContain("trains")
    const plain = toModelInfo(
      canonical("deepseek-v4", { trains_on_data: "no" }),
      PROVIDER,
      new Set<string>(),
      { cost: false, context: false, dataPolicy: false },
    )
    expect(plain.name).toBe("deepseek-v4")
  })
})

describe("buildModels options", () => {
  it("sorts by name, cost and context while keeping pinned ids first", () => {
    const entries = [
      canonical("zeta", { cost_in: 9, cost_out: 9, context: 8_000 }),
      canonical("alpha", { cost_in: 0, cost_out: 0, context: 32_000 }),
      canonical("mid", { cost_in: 1, cost_out: 1, context: 128_000 }),
    ]
    const names = buildModels(entries, PROVIDER, false, { sort: "name" }).map((m) => String(m.id))
    expect(names.indexOf("alpha")).toBeLessThan(names.indexOf("mid"))
    expect(names.indexOf("mid")).toBeLessThan(names.indexOf("zeta"))
    const costs = buildModels(entries, PROVIDER, false, { sort: "cost" }).map((m) => String(m.id))
    expect(costs.indexOf("alpha")).toBeLessThan(costs.indexOf("mid"))
    expect(costs.indexOf("mid")).toBeLessThan(costs.indexOf("zeta"))
    const contexts = buildModels(entries, PROVIDER, false, { sort: "context" }).map((m) => String(m.id))
    expect(contexts.indexOf("mid")).toBeLessThan(contexts.indexOf("alpha"))
    expect(contexts.indexOf("alpha")).toBeLessThan(contexts.indexOf("zeta"))
    const pinned = buildModels(entries, PROVIDER, false, { order: ["zeta"] }).map((m) => String(m.id))
    expect(pinned[0]).toBe("zeta")
  })

  it("hides models whose provider is not explicitly no-training", () => {
    const entries = [
      preset("low"),
      canonical("safe", { trains_on_data: "no" }),
      canonical("maybe", { trains_on_data: "unknown" }),
      canonical("trainer", { trains_on_data: "yes" }),
    ]
    const ids = buildModels(entries, PROVIDER, false, { hideTraining: true }).map((m) => String(m.id))
    expect(ids).toContain("safe")
    expect(ids).not.toContain("maybe")
    expect(ids).not.toContain("trainer")
    expect(ids.slice(0, PRESET_ORDER.length)).toEqual([...PRESET_ORDER])
  })
})

describe("buildModels", () => {
  it("keeps every preset in order and fills presets missing from the gateway", () => {
    const models = buildModels([canonical("deepseek-v4"), preset("low")], PROVIDER)
    expect(models.slice(0, PRESET_ORDER.length).map((m) => m.id)).toEqual([...PRESET_ORDER])
    expect(models.map((m) => m.id)).toContain("deepseek-v4")
  })

  it("excludes aliases by default and includes them on request", () => {
    const entries = [preset("low"), canonical("deepseek-v4"), alias("openrouter/deepseek-v4")]
    expect(buildModels(entries, PROVIDER).map((m) => m.id)).not.toContain("openrouter--deepseek-v4")
    expect(buildModels(entries, PROVIDER, true).map((m) => m.id)).toContain("openrouter--deepseek-v4")
  })

  it("preserves canonical models after the presets", () => {
    const ids = buildModels([canonical("alpha"), canonical("beta")], PROVIDER).map((m) => m.id)
    expect(ids.slice(-2)).toEqual(["alpha", "beta"])
  })
})

describe("inventorySignature", () => {
  it("is stable across ordering and changes when a model changes", () => {
    const a = buildModels([canonical("alpha"), canonical("beta")], PROVIDER)
    const b = buildModels([canonical("beta"), canonical("alpha")], PROVIDER)
    expect(inventorySignature(a)).toBe(inventorySignature(b))
    const changed = buildModels([canonical("alpha", { cost_in: 9 }), canonical("beta")], PROVIDER)
    expect(inventorySignature(a)).not.toBe(inventorySignature(changed))
  })
})

describe("fetchRouterInventory", () => {
  it("sends a bearer token and parses the gateway inventory", async () => {
    const fetchImpl = vi.fn<FetchLike>(async () =>
      response({
        object: "list",
        data: [
          { id: "low", object: "model", created: 1_700_000_000, owned_by: "router", router: { kind: "preset" } },
          { id: "  ", object: "model" },
        ],
      }),
    )
    const entries = await fetchRouterInventory(
      { modelsURL: "https://gw/v1/models", apiKey: "secret", timeoutMs: 1_000 },
      fetchImpl,
    )
    expect(entries).toHaveLength(1)
    expect(entries[0]).toMatchObject({ id: "low", created: 1_700_000_000, owned_by: "router" })
    const [, init] = fetchImpl.mock.calls[0]
    expect(init?.headers?.authorization).toBe("Bearer secret")
    expect(init?.headers?.accept).toBe("application/json")
  })

  it("omits Authorization when no key is configured", async () => {
    const fetchImpl = vi.fn<FetchLike>(async () => response({ data: [{ id: "low" }] }))
    await fetchRouterInventory({ modelsURL: "https://gw/v1/models", timeoutMs: 1_000 }, fetchImpl)
    const [, init] = fetchImpl.mock.calls[0]
    expect(init?.headers?.authorization).toBeUndefined()
  })

  it("raises typed errors for auth, HTTP, parse and empty responses", async () => {
    const run = (fetchImpl: FetchLike) =>
      fetchRouterInventory({ modelsURL: "https://gw/v1/models", timeoutMs: 1_000 }, fetchImpl)
    await expect(run(async () => response({}, 401))).rejects.toMatchObject({ code: "auth" })
    await expect(run(async () => response({}, 500))).rejects.toMatchObject({ code: "http" })
    await expect(run(async () => response({ nope: true }))).rejects.toMatchObject({ code: "parse" })
    await expect(run(async () => response({ data: [] }))).rejects.toMatchObject({ code: "empty" })
    await expect(
      run(async () => {
        throw new Error("offline")
      }),
    ).rejects.toMatchObject({ code: "network" })
  })
})

describe("RouterDiscovery", () => {
  it("starts from the static presets and caches the last good inventory", async () => {
    const answers: Array<RouterModelEntry[] | Error> = [
      [preset("low"), canonical("deepseek-v4")],
      new Error("offline"),
    ]
    const discovery = new RouterDiscovery({ ...parseRouterOptions({ baseURL: "https://gw" }) }, async () => {
      const next = answers.shift()
      if (next instanceof Error) throw next
      return next ?? []
    })

    expect(discovery.current().map((m) => m.id)).toEqual([...PRESET_ORDER])
    expect(discovery.modelsURL).toBe("https://gw/v1/models")
    expect(discovery.apiBaseURL).toBe("https://gw/v1")

    expect(await discovery.refresh()).toBe(true)
    expect(discovery.current().map((m) => m.id)).toContain("deepseek-v4")

    // A later failure must not drop the last good inventory.
    expect(await discovery.refresh()).toBe(false)
    expect(discovery.current().map((m) => m.id)).toContain("deepseek-v4")
  })

  it("does not report a change when the inventory is unchanged", async () => {
    const entries = [preset("low"), canonical("deepseek-v4")]
    const discovery = new RouterDiscovery(parseRouterOptions({}), async () => entries)
    expect(await discovery.refresh()).toBe(true)
    expect(await discovery.refresh()).toBe(false)
  })

  it("passes the resolved key and timeout to the fetcher", async () => {
    const calls: Array<{ modelsURL: string; apiKey?: string; timeoutMs: number }> = []
    const discovery = new RouterDiscovery(
      parseRouterOptions({ baseURL: "https://gw", apiKey: "sk-x", timeoutMs: 1234 }),
      async (input) => {
        calls.push(input)
        return [preset("low")]
      },
    )
    await discovery.refresh()
    expect(calls[0]).toEqual({
      modelsURL: "https://gw/v1/models",
      apiKey: "sk-x",
      timeoutMs: 1234,
    })
  })
})

describe("normalizeDataPolicy", () => {
  it("accepts only explicit yes/no declarations", () => {
    expect(normalizeDataPolicy("no")).toBe("no")
    expect(normalizeDataPolicy(" YES ")).toBe("yes")
    expect(normalizeDataPolicy("maybe")).toBe("unknown")
    expect(normalizeDataPolicy(undefined)).toBe("unknown")
  })
})

describe("buildRouterCatalog", () => {
  it("indexes gateway and selectable ids with policy and pricing", () => {
    const entries = [
      preset("low", { trains_on_data: "no", approx_cost_per_1m: 0 }),
      canonical("deepseek-v4", { trains_on_data: "yes", blended_cost: 2.5, context: 200_000 }),
      alias("openrouter/deepseek-v4", { trains_on_data: "no" }),
    ]
    const catalog = buildRouterCatalog(entries, {
      ...parseRouterOptions({ includeAliases: true }),
      providerID: PROVIDER,
    })

    expect(catalog.models.get("low")?.trainsOnData).toBe("no")
    expect(catalog.models.get("low")?.blendedCost).toBe(0)
    expect(catalog.models.get("deepseek-v4")?.trainsOnData).toBe("yes")
    expect(catalog.models.get("deepseek-v4")?.context).toBe(200_000)

    // Aliases contain slashes, so OpenCode selects the collision-safe id.
    const safe = "openrouter--deepseek-v4"
    expect(catalog.models.get("openrouter/deepseek-v4")?.trainsOnData).toBe("no")
    expect(catalog.models.get(safe)).toBe(catalog.models.get("openrouter/deepseek-v4"))
  })

  it("reports unknown when the provider declaration is missing", () => {
    const catalog = buildRouterCatalog([canonical("deepseek-v4")], parseRouterOptions({}))
    expect(catalog.models.get("deepseek-v4")?.trainsOnData).toBe("unknown")
  })
})

describe("formatRouterBadge", () => {
  it("summarises cost, context and a declared policy", () => {
    expect(
      formatRouterBadge({
        id: "deepseek-v4",
        kind: "canonical",
        trainsOnData: "no",
        blendedCost: 2,
        context: 128_000,
      }),
    ).toBe("$2/1M · 128k · no-train")
  })

  it("derives blended cost and fills gaps from the OpenCode model entry", () => {
    expect(
      formatRouterBadge(
        { id: "x", kind: "canonical", trainsOnData: "yes", costIn: 1, costOut: 4 },
        { context: 200_000 },
      ),
    ).toBe("$1.75/1M · 200k · trains")
    expect(formatRouterBadge(undefined, { costIn: 0, costOut: 0, context: 200_000 })).toBe(
      "free · 200k · policy unknown",
    )
  })

  it("still reports the policy when pricing is unknown", () => {
    expect(formatRouterBadge(undefined)).toBe("policy unknown")
  })
})

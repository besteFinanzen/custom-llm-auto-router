/**
 * Dynamic provider discovery for the router-tags plugin.
 *
 * The plugin registers the gateway as an OpenAI-compatible provider and mirrors
 * the gateway's `/v1/models` inventory. Keep everything here free of OpenCode
 * host state: options, conversion, safe selectable IDs and the last-good cache
 * are pure and directly testable.
 */
import { Model, Provider } from "@opencode/plugin"

export const DEFAULT_BASE_URL = "https://tracker.nizent.de"
export const DEFAULT_PROVIDER_ID = "router"
export const DEFAULT_API_KEY_ENV = "OPENCODE_ROUTER_TOKEN"
export const DEFAULT_REFRESH_SECONDS = 300
export const DEFAULT_TIMEOUT_MS = 5_000
export const PROVIDER_NAME = "Auto Router (llm-auto-router)"
export const PROVIDER_PACKAGE = "@opencode/ai/providers/openai-compatible"
export const USER_AGENT = "llm-auto-router-opencode-plugin/1.0"

export interface PresetDefault {
  name: string
  context: number
  output: number
}

/** Fallback inventory used until the gateway responds (and when the first fetch fails). */
export const PRESET_DEFAULTS: Readonly<Record<string, PresetDefault>> = {
  low: { name: "Router Low (~free)", context: 200_000, output: 32_000 },
  medium: { name: "Router Medium (<=$0.60/1M)", context: 131_072, output: 32_000 },
  high: { name: "Router High (<=$5/1M)", context: 131_072, output: 32_000 },
  orchestrator: { name: "Router Orchestrator (<=$5/1M, agentic)", context: 200_000, output: 32_000 },
  coder: { name: "Router Coder (<=$2/1M)", context: 131_072, output: 32_768 },
}

export const PRESET_ORDER = ["low", "medium", "high", "orchestrator", "coder"] as const

export interface RouterOptions {
  providerID: string
  baseURL: string
  apiKey?: string
  apiKeyEnv: string
  includeAliases: boolean
  refreshSeconds: number
  timeoutMs: number
}

export interface GatewayEndpoints {
  /** GET endpoint that lists the gateway inventory. */
  modelsURL: string
  /** OpenAI-compatible base URL for the provider's chat requests. */
  apiBaseURL: string
}

export type ModelKind = "preset" | "canonical" | "alias"

export interface RouterModelEntry {
  id: string
  object?: string
  created?: number
  owned_by?: string
  router?: Record<string, unknown>
}

export interface FetchResponseLike {
  ok: boolean
  status: number
  json(): Promise<unknown>
}

export type FetchLike = (
  input: string,
  init?: { headers?: Record<string, string>; signal?: AbortSignal },
) => Promise<FetchResponseLike>

export type InventoryFetcher = (input: {
  modelsURL: string
  apiKey?: string
  timeoutMs: number
}) => Promise<RouterModelEntry[]>

export class RouterDiscoveryError extends Error {
  constructor(
    readonly code: "network" | "auth" | "http" | "parse" | "empty",
    message: string,
  ) {
    super(message)
    this.name = "RouterDiscoveryError"
  }
}

function asRecord(value: unknown): Record<string, unknown> | undefined {
  return value && typeof value === "object" && !Array.isArray(value)
    ? (value as Record<string, unknown>)
    : undefined
}

function asString(value: unknown): string | undefined {
  if (typeof value !== "string") return undefined
  const trimmed = value.trim()
  return trimmed || undefined
}

function asNumber(value: unknown): number | undefined {
  if (typeof value === "number" && Number.isFinite(value)) return value
  if (typeof value === "string" && value.trim()) {
    const parsed = Number(value)
    if (Number.isFinite(parsed)) return parsed
  }
  return undefined
}

function asBoolean(value: unknown): boolean | undefined {
  if (typeof value === "boolean") return value
  if (value === "true") return true
  if (value === "false") return false
  return undefined
}

function pickNumber(record: Record<string, unknown> | undefined, ...keys: string[]): number | undefined {
  if (!record) return undefined
  for (const key of keys) {
    const value = asNumber(record[key])
    if (value !== undefined) return value
  }
  return undefined
}

function pickString(record: Record<string, unknown> | undefined, ...keys: string[]): string | undefined {
  if (!record) return undefined
  for (const key of keys) {
    const value = asString(record[key])
    if (value !== undefined) return value
  }
  return undefined
}

function pickBoolean(record: Record<string, unknown> | undefined, ...keys: string[]): boolean | undefined {
  if (!record) return undefined
  for (const key of keys) {
    const value = asBoolean(record[key])
    if (value !== undefined) return value
  }
  return undefined
}

/** Normalise the user-facing base URL into the inventory and API endpoints. */
export function gatewayEndpoints(baseURL: string): GatewayEndpoints {
  let trimmed = (baseURL || "").trim().replace(/\/+$/, "")
  if (!trimmed) trimmed = DEFAULT_BASE_URL
  if (/\/v1\/models$/i.test(trimmed)) {
    return { modelsURL: trimmed, apiBaseURL: trimmed.slice(0, -"/models".length) }
  }
  if (/\/v1$/i.test(trimmed)) {
    return { modelsURL: `${trimmed}/models`, apiBaseURL: trimmed }
  }
  if (/\/models$/i.test(trimmed)) {
    return { modelsURL: trimmed, apiBaseURL: trimmed.slice(0, -"/models".length) }
  }
  return { modelsURL: `${trimmed}/v1/models`, apiBaseURL: `${trimmed}/v1` }
}

/** Read plugin options from `ctx.options`, falling back safely on bad values. */
export function parseRouterOptions(input: unknown): RouterOptions {
  const record = asRecord(input) ?? {}
  const rawProviderID = asString(record.providerID)
  const providerID =
    rawProviderID && /^[A-Za-z0-9][A-Za-z0-9._-]*$/.test(rawProviderID)
      ? rawProviderID
      : DEFAULT_PROVIDER_ID

  const rawBaseURL = asString(record.baseURL) ?? DEFAULT_BASE_URL
  let baseURL = rawBaseURL
  try {
    const parsed = new URL(rawBaseURL)
    if (parsed.protocol !== "http:" && parsed.protocol !== "https:") baseURL = DEFAULT_BASE_URL
  } catch {
    baseURL = DEFAULT_BASE_URL
  }

  const refresh = asNumber(record.refreshSeconds)
  const timeout = asNumber(record.timeoutMs)
  return {
    providerID,
    baseURL,
    apiKey: asString(record.apiKey),
    apiKeyEnv: asString(record.apiKeyEnv) ?? DEFAULT_API_KEY_ENV,
    includeAliases: record.includeAliases === true,
    refreshSeconds:
      refresh === undefined ? DEFAULT_REFRESH_SECONDS : Math.min(86_400, Math.max(0, refresh)),
    timeoutMs: timeout === undefined ? DEFAULT_TIMEOUT_MS : Math.min(60_000, Math.max(500, timeout)),
  }
}

/** Resolve the bearer key from the literal option first, then its configured env name. */
export function resolveApiKey(
  options: Pick<RouterOptions, "apiKey" | "apiKeyEnv">,
  env: Readonly<Record<string, string | undefined>> = process.env,
): string | undefined {
  return asString(options.apiKey) ?? asString(env[options.apiKeyEnv])
}

export function modelKind(entry: RouterModelEntry): ModelKind {
  const meta = asRecord(entry.router)
  const declared = asString(meta?.kind)
  if (declared === "preset" || declared === "canonical" || declared === "alias") return declared
  if (Object.prototype.hasOwnProperty.call(PRESET_DEFAULTS, entry.id)) return "preset"
  if (entry.id.includes("/")) return "alias"
  return "canonical"
}

/**
 * Turn a gateway model id into a selectable OpenCode model id.
 *
 * `Model.Ref` splits provider/model at the first slash, so an alias such as
 * `openrouter/deepseek-v4` cannot be used as `id`. Replace slashes with `--`
 * (the gateway's own canonical encoding) and make collisions deterministic.
 */
export function safeModelID(gatewayID: string, used: Set<string>): string {
  let base = gatewayID
    .trim()
    .replace(/^\/+|\/+$/g, "")
    .replace(/\//g, "--")
    .replace(/[\s\u0000-\u001f\u007f]+/g, "-")
  if (!base) base = "model"
  let id = base
  let suffix = 2
  while (used.has(id)) id = `${base}--${suffix++}`
  used.add(id)
  return id
}

function releasedAt(entry: RouterModelEntry, meta: Record<string, unknown> | undefined): number {
  const explicit = pickNumber(meta, "released", "release_date")
  if (explicit !== undefined) return explicit
  const created = asNumber(entry.created)
  if (created === undefined) return 0
  // OpenAI `created` is seconds; models.dev timestamps are milliseconds.
  return created > 100_000_000_000 ? created : created * 1000
}

function modelNames(
  entry: RouterModelEntry,
  kind: ModelKind,
  meta: Record<string, unknown> | undefined,
): { name: string; family: string } {
  const explicit = pickString(meta, "name", "label")
  const upstream = pickString(meta, "upstream")
  if (kind === "preset") {
    const known = PRESET_DEFAULTS[entry.id]
    return {
      name: explicit ?? known?.name ?? `Router ${entry.id}`,
      family: pickString(meta, "family") ?? entry.id,
    }
  }
  if (kind === "alias") {
    return {
      name: explicit ?? entry.id,
      family: pickString(meta, "family") ?? pickString(meta, "canonical") ?? upstream ?? entry.id,
    }
  }
  return {
    name: explicit ?? upstream ?? entry.id,
    family: pickString(meta, "family") ?? pickString(meta, "canonical") ?? upstream ?? entry.id,
  }
}

function modalities(meta: Record<string, unknown> | undefined, key: "input" | "output"): string[] {
  const direct = meta?.[key]
  if (Array.isArray(direct)) {
    return direct.map((value) => String(value).toLowerCase()).filter(Boolean)
  }
  const nested = asRecord(meta?.modalities)?.[key]
  if (Array.isArray(nested)) {
    return nested.map((value) => String(value).toLowerCase()).filter(Boolean)
  }
  return []
}

function statusOf(meta: Record<string, unknown> | undefined): Model.Info["status"] {
  const value = pickString(meta, "status")
  if (value === "alpha" || value === "beta" || value === "deprecated" || value === "active") return value
  return "active"
}

/** Convert one gateway entry into an OpenCode `Model.Info`. */
export function toModelInfo(
  entry: RouterModelEntry,
  providerID: string,
  used: Set<string> = new Set(),
): Model.Info {
  const kind = modelKind(entry)
  const meta = asRecord(entry.router)
  const preset = PRESET_DEFAULTS[entry.id]
  const safeID = safeModelID(entry.id, used)
  const inputModalities = modalities(meta, "input")
  const outputModalities = modalities(meta, "output")
  const declaredType = pickString(meta, "type")
  const imageInput =
    pickBoolean(meta, "image", "vision") === true || inputModalities.includes("image")
  const imageOutput =
    declaredType === "image" || (outputModalities.includes("image") && !outputModalities.includes("text"))
  const tools = pickBoolean(meta, "tools", "tool_call", "toolCall") ?? true
  const available = pickBoolean(meta, "available")
  const enabled =
    available !== false &&
    pickBoolean(meta, "enabled") !== false &&
    pickBoolean(meta, "disabled") !== true

  const context =
    pickNumber(meta, "context", "context_window") ??
    pickNumber(asRecord(meta?.limit), "context") ??
    preset?.context ??
    200_000
  const output =
    pickNumber(meta, "output", "max_output", "max_output_tokens") ??
    pickNumber(asRecord(meta?.limit), "output") ??
    preset?.output ??
    32_000
  const costIn =
    pickNumber(meta, "cost_in", "approx_cost_in", "input_cost") ??
    pickNumber(asRecord(meta?.cost), "input")
  const costOut =
    pickNumber(meta, "cost_out", "approx_cost_out", "output_cost") ??
    pickNumber(asRecord(meta?.cost), "output")
  // `Model.Cost` carries the branded USD-per-million schemas, so build entries
  // through its field makers instead of casting plain numbers.
  const usd = Model.Cost.fields.input.make
  const cost: Model.Info["cost"] =
    costIn === undefined && costOut === undefined
      ? []
      : [
          {
            input: usd(costIn ?? 0),
            output: Model.Cost.fields.output.make(costOut ?? 0),
            cache: {
              read: Model.Cost.fields.cache.fields.read.make(0),
              write: Model.Cost.fields.cache.fields.write.make(0),
            },
          },
        ]

  const names = modelNames(entry, kind, meta)
  const base = Model.Info.default(
    Provider.ID.make(providerID),
    Model.ID.make(safeID),
  )
  return {
    ...base,
    modelID: Model.ID.make(entry.id),
    providerID: Provider.ID.make(providerID),
    type: imageOutput ? "image" : "chat",
    family: Model.Family.make(names.family),
    name: names.name,
    capabilities: {
      tools,
      input: imageInput ? ["text", "image"] : ["text"],
      output: imageOutput ? ["image"] : ["text"],
    },
    time: { released: releasedAt(entry, meta) },
    cost,
    status: statusOf(meta),
    enabled,
    limit: { context, output },
  }
}

function fallbackPresetModel(name: string, providerID: string, used: Set<string>): Model.Info {
  const fallback = PRESET_DEFAULTS[name] ?? { name: `Router ${name}`, context: 200_000, output: 32_000 }
  return toModelInfo(
    {
      id: name,
      router: {
        kind: "preset",
        name: fallback.name,
        context: fallback.context,
        output: fallback.output,
        tools: true,
        available: true,
      },
    },
    providerID,
    used,
  )
}

/** Static preset inventory used before the first successful refresh. */
export function fallbackPresetModels(providerID: string): Model.Info[] {
  const used = new Set<string>()
  return PRESET_ORDER.map((name) => fallbackPresetModel(name, providerID, used))
}

/**
 * Build the provider inventory from `/v1/models` entries.
 *
 * Presets and canonical models are always included; aliases only when the
 * operator opts in. Missing presets are filled from the static fallback so a
 * partially-populated gateway response cannot remove the default presets.
 */
export function buildModels(
  entries: readonly RouterModelEntry[],
  providerID: string,
  includeAliases = false,
): Model.Info[] {
  const presets: RouterModelEntry[] = []
  const canonicals: RouterModelEntry[] = []
  const aliases: RouterModelEntry[] = []
  for (const entry of entries) {
    const kind = modelKind(entry)
    if (kind === "preset") presets.push(entry)
    else if (kind === "canonical") canonicals.push(entry)
    else if (includeAliases) aliases.push(entry)
  }

  const used = new Set<string>()
  const models: Model.Info[] = []
  const byID = new Map(presets.map((entry) => [entry.id, entry]))
  for (const name of PRESET_ORDER) {
    const entry = byID.get(name)
    if (entry) {
      models.push(toModelInfo(entry, providerID, used))
      byID.delete(name)
    } else {
      models.push(fallbackPresetModel(name, providerID, used))
    }
  }
  for (const entry of byID.values()) models.push(toModelInfo(entry, providerID, used))
  for (const entry of canonicals) models.push(toModelInfo(entry, providerID, used))
  for (const entry of aliases) models.push(toModelInfo(entry, providerID, used))
  return models
}

/** Stable comparison key so refreshes that changed nothing do not reload OpenCode. */
export function inventorySignature(models: readonly Model.Info[]): string {
  return JSON.stringify(
    models
      .map((model) => ({
        id: model.id,
        modelID: model.modelID,
        name: model.name,
        family: model.family ?? null,
        type: model.type ?? null,
        enabled: model.enabled,
        status: model.status,
        tools: model.capabilities.tools,
        input: model.capabilities.input,
        output: model.capabilities.output,
        context: model.limit.context,
        outputLimit: model.limit.output,
        cost: model.cost,
        released: model.time.released,
      }))
      .sort((a, b) => String(a.id).localeCompare(String(b.id))),
  )
}

export function fetchRouterInventory(
  input: { modelsURL: string; apiKey?: string; timeoutMs: number },
  fetchImpl: FetchLike = globalThis.fetch as FetchLike,
): Promise<RouterModelEntry[]> {
  return (async () => {
    const headers: Record<string, string> = {
      accept: "application/json",
      "user-agent": USER_AGENT,
    }
    if (input.apiKey) headers.authorization = `Bearer ${input.apiKey}`

    const controller = new AbortController()
    const timer = setTimeout(() => controller.abort(), input.timeoutMs)
    let response: FetchResponseLike
    try {
      response = await fetchImpl(input.modelsURL, { headers, signal: controller.signal })
    } catch {
      throw new RouterDiscoveryError("network", "router /v1/models request failed")
    } finally {
      clearTimeout(timer)
    }

    if (!response.ok) {
      const code = response.status === 401 || response.status === 403 ? "auth" : "http"
      throw new RouterDiscoveryError(code, `router /v1/models returned HTTP ${response.status}`)
    }

    let payload: unknown
    try {
      payload = await response.json()
    } catch {
      throw new RouterDiscoveryError("parse", "router /v1/models returned invalid JSON")
    }
    const data = asRecord(payload)?.data
    if (!Array.isArray(data)) {
      throw new RouterDiscoveryError("parse", "router /v1/models response has no data array")
    }
    const entries: RouterModelEntry[] = []
    for (const item of data) {
      const record = asRecord(item)
      const id = asString(record?.id)
      if (!record || !id) continue
      entries.push({
        id,
        object: asString(record.object),
        created: asNumber(record.created),
        owned_by: asString(record.owned_by),
        router: asRecord(record.router),
      })
    }
    if (!entries.length) {
      throw new RouterDiscoveryError("empty", "router /v1/models returned no usable models")
    }
    return entries
  })()
}

/**
 * Caches the last good inventory. Failed or empty refreshes leave the previous
 * inventory in place; `refresh()` returns true only when the inventory changed.
 */
export class RouterDiscovery {
  private models: Model.Info[]
  private signature: string
  private readonly endpoints: GatewayEndpoints

  constructor(
    private readonly options: RouterOptions,
    private readonly fetcher: InventoryFetcher = (input) => fetchRouterInventory(input),
  ) {
    this.endpoints = gatewayEndpoints(options.baseURL)
    this.models = fallbackPresetModels(options.providerID)
    this.signature = inventorySignature(this.models)
  }

  get apiBaseURL(): string {
    return this.endpoints.apiBaseURL
  }

  get modelsURL(): string {
    return this.endpoints.modelsURL
  }

  current(): readonly Model.Info[] {
    return [...this.models]
  }

  async refresh(): Promise<boolean> {
    let entries: RouterModelEntry[]
    try {
      entries = await this.fetcher({
        modelsURL: this.endpoints.modelsURL,
        apiKey: resolveApiKey(this.options),
        timeoutMs: this.options.timeoutMs,
      })
    } catch {
      // Keep the last good inventory (or the static fallback on first failure).
      return false
    }
    const models = buildModels(entries, this.options.providerID, this.options.includeAliases)
    if (!models.length) return false
    const signature = inventorySignature(models)
    if (signature === this.signature) return false
    this.models = models
    this.signature = signature
    return true
  }
}

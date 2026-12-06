/**
 * TUI part: show the selected router model's cost, context window and data
 * policy above the prompt composer.
 *
 * The built-in model picker is not a slot, so this badge is the closest the
 * plugin can get to "more information in OpenCode" without adding a dialog.
 * The server part keeps supplying the ordered, labelled model list.
 */
import { Plugin } from "@opencode/plugin/tui"
import { Show, createMemo, createSignal } from "solid-js"
import {
  buildRouterCatalog,
  fetchRouterInventory,
  formatRouterBadge,
  gatewayEndpoints,
  parseRouterOptions,
  resolveApiKey,
  type RouterBadgeFacts,
  type RouterCatalog,
} from "./discovery.js"

export default Plugin.define({
  id: "router-tags.tui",
  setup(context) {
    const options = parseRouterOptions(context.options)
    const endpoints = gatewayEndpoints(options.baseURL)
    const location = context.location ?? context.data.location.default()
    const [catalog, setCatalog] = createSignal<RouterCatalog>()

    const refresh = async () => {
      try {
        const entries = await fetchRouterInventory({
          modelsURL: endpoints.modelsURL,
          apiKey: resolveApiKey(options),
          timeoutMs: options.timeoutMs,
        })
        setCatalog(buildRouterCatalog(entries, options))
      } catch {
        // Keep the last good catalog; without one the badge falls back to
        // OpenCode's model entry and reports the policy as unknown.
      }
    }

    void refresh()
    void context.data.location.model.sync(location).catch(() => {})

    let timer: ReturnType<typeof setInterval> | undefined
    if (options.refreshSeconds > 0) {
      timer = setInterval(() => void refresh(), options.refreshSeconds * 1_000)
      timer.unref?.()
    }

    const badge = createMemo(() => {
      const current = context.ui.model.current()
      if (!current || current.providerID !== options.providerID) return undefined

      const selected = (context.data.location.model.list(location) ?? []).find(
        (model) =>
          String(model.modelID) === current.modelID || String(model.id) === current.modelID,
      )
      const cost = selected?.cost?.[0]
      const fallback: RouterBadgeFacts | undefined = selected
        ? {
            costIn: cost ? Number(cost.input) : undefined,
            costOut: cost ? Number(cost.output) : undefined,
            context: Number(selected.limit?.context) || undefined,
          }
        : undefined
      return formatRouterBadge(catalog()?.models.get(current.modelID), fallback)
    })

    const unregister = context.ui.slot({
      append: "session.composer.top",
      render: () => (
        <Show when={badge()}>
          {(text: () => string) => <text fg={context.theme.text.base}>{text()}</text>}
        </Show>
      ),
    })

    return () => {
      unregister()
      if (timer) clearInterval(timer)
    }
  },
})

import { Plugin, Provider } from "@opencode/plugin"
import { hostname } from "node:os"
import * as path from "node:path"
import { execFile } from "node:child_process"
import { promisify } from "node:util"
import {
  PROVIDER_NAME,
  PROVIDER_PACKAGE,
  RouterDiscovery,
  parseRouterOptions,
  resolveApiKey,
} from "./discovery.js"
import {
  COMMIT_LOG_FORMAT,
  CommitWatcher,
  headersWithToken,
  normalizeRemote,
  parseCommitLog,
  parseGitState,
  requestHeaders,
  snapshotFingerprint,
  trackerBaseUrl,
  extractFileChanges,
  type CommitRecord,
  type GitSnapshot,
  type Identity,
} from "./tracking.js"

const exec = promisify(execFile)

const DEVICE = process.env.OPENCODE_DEVICE || hostname()
const TOOL = "opencode"
const TOOL_VERSION = process.env.OPENCODE_VERSION || undefined

type IdentityCache = Map<string, Promise<Identity | undefined>>

/** Resolve identity per session using the session's own directory. */
async function sessionIdentity(ctx: any, sessionID: string, kind: string, agent?: string): Promise<Identity> {
  const base: Identity = {
    session: sessionID,
    kind,
    device: DEVICE,
    tool: TOOL,
    toolVersion: TOOL_VERSION,
    agent,
    job: process.env.OPENCODE_JOB || undefined,
  }
  let location = ctx.location as { directory?: string; project?: { canonical?: string; directory?: string; id?: string } } | undefined
  try {
    const session = await ctx.session.get({ sessionID })
    if (session?.location?.directory) {
      // The session's effective directory combines location.directory with an
      // optional subpath (e.g. a session scoped to a workspace subdirectory).
      const effectiveDir = path.resolve(session.location.directory, session.subpath ?? "")
      location = { ...location, directory: effectiveDir }
      base.sessionDirectory = effectiveDir
      base.worktree = effectiveDir
    }
  } catch {
    /* fall back to the instance location */
  }
  const directory = location?.directory
  const project = location?.project
  const instanceRoot = project?.canonical || project?.directory
  if (project?.id && !directory) base.project = project.id
  if (instanceRoot && !directory) base.projectRoot = instanceRoot
  const cwd = directory || instanceRoot
  if (!cwd) return base
  try {
    const [{ stdout: head }, { stdout: branchOut }, { stdout: gitRoot }] = await Promise.all([
      exec("git", ["rev-parse", "HEAD"], { cwd }),
      exec("git", ["rev-parse", "--abbrev-ref", "HEAD"], { cwd }),
      exec("git", ["rev-parse", "--show-toplevel"], { cwd }),
    ])
    base.head = head.trim() || undefined
    const branch = branchOut.trim()
    base.branch = branch && branch !== "HEAD" ? branch : undefined
    const root = gitRoot.trim() || undefined
    base.repoRoot = root
    const remote = await remoteFromGit(cwd)
    if (remote) base.repoRemote = remote
    if (!directory && instanceRoot && root && instanceRoot === root && project?.id) {
      // Session is in the instance's canonical project checkout.
      base.project = project.id
      base.projectRoot = instanceRoot
    } else {
      base.projectRoot = root
      if (!base.project) {
        base.project = remote ? normalizeRemote(remote) : (root ? `path:${root}` : undefined)
      }
    }
  } catch {
    /* not a git repository: requests are tagged x-oc-no-git instead */
  }
  return base
}

async function remoteFromGit(cwd: string): Promise<string | undefined> {
  try {
    const { stdout } = await exec("git", ["remote", "get-url", "origin"], { cwd })
    return stdout.trim() || undefined
  } catch {
    return undefined
  }
}

async function gitSnapshot(cwd: string): Promise<GitSnapshot | undefined> {
  try {
    const [{ stdout: status }, { stdout: numstat }] = await Promise.all([
      exec("git", ["status", "--porcelain=v1", "-b"], { cwd, maxBuffer: 4 * 1024 * 1024 }),
      exec("git", ["diff", "--numstat", "HEAD"], { cwd, maxBuffer: 4 * 1024 * 1024 }),
    ])
    const snapshot = parseGitState(status, numstat)
    const [{ stdout: head }, { stdout: gitRoot }] = await Promise.all([
      exec("git", ["rev-parse", "HEAD"], { cwd }),
      exec("git", ["rev-parse", "--show-toplevel"], { cwd }),
    ])
    snapshot.head = head.trim() || undefined
    snapshot.repoRoot = gitRoot.trim() || cwd
    return snapshot
  } catch {
    return undefined
  }
}

async function newCommits(cwd: string, since?: string, branch?: string): Promise<CommitRecord[]> {
  const format = COMMIT_LOG_FORMAT
  const args = since ? ["log", `${since}..HEAD`, format] : ["log", "-n", "5", "HEAD", format]
  const { stdout } = await exec("git", args, { cwd, maxBuffer: 4 * 1024 * 1024 })
  return parseCommitLog(stdout, branch)
}

async function post(pathname: string, body: unknown): Promise<void> {
  const base = trackerBaseUrl()
  if (!base) return
  try {
    await fetch(`${base}${pathname}`, {
      method: "POST",
      headers: headersWithToken(),
      body: JSON.stringify(body),
    })
  } catch {
    /* tracking is best-effort: never break the user's session */
  }
}

export default Plugin.define({
  id: "router-tags",
  async setup(ctx) {
    // 0. dynamic `router` provider: mirror the gateway's /v1/models inventory.
    // Provider transforms are synchronous, so the inventory is fetched and
    // cached first; `ctx.provider.reload()` re-runs the transform afterwards.
    const routerOptions = parseRouterOptions(ctx.options)
    const discovery = new RouterDiscovery(routerOptions)
    const routerProviderID = Provider.ID.make(routerOptions.providerID)

    const providerInfo = (): Provider.Info => {
      const apiKey = resolveApiKey(routerOptions)
      return {
        ...Provider.Info.empty(routerProviderID),
        name: PROVIDER_NAME,
        activation: "enabled",
        package: PROVIDER_PACKAGE,
        settings: {
          baseURL: discovery.apiBaseURL,
          // `false` tells the OpenAI-compatible provider to send no key for an
          // unauthenticated gateway; an absent key would trigger an auth prompt.
          apiKey: apiKey ?? false,
        },
      }
    }

    const providerRegistration = await ctx.provider.transform((editor) => {
      const info = providerInfo()
      if (editor.get(routerProviderID)) {
        editor.update(routerProviderID, (provider) => {
          provider.name = info.name
          provider.activation = info.activation
          provider.package = info.package
          provider.settings = info.settings
        })
        editor.models.set(routerProviderID, discovery.current())
      } else {
        editor.add({ info, models: discovery.current() })
      }
    })

    let refreshing = false
    const refreshInventory = async () => {
      if (refreshing) return
      refreshing = true
      try {
        if (await discovery.refresh()) await ctx.provider.reload()
      } catch {
        /* keep the last good inventory: discovery already ignores failures */
      } finally {
        refreshing = false
      }
    }
    void refreshInventory()

    const watcher = new CommitWatcher()
    const fingerprints = new Map<string, string>()
    const identities: IdentityCache = new Map()

    const identityFor = (sessionID: string, kind: string, agent?: string) => {
      const key = `${sessionID}|${kind}|${agent ?? ""}`
      let promise = identities.get(key)
      if (!promise) {
        promise = sessionIdentity(ctx, sessionID, kind, agent)
        identities.set(key, promise)
        // identity is cheap but not free: refresh it every 30 seconds
        setTimeout(() => identities.delete(key), 30_000)
      }
      return promise
    }

    const observe = async (identity: Identity): Promise<void> => {
      const cwd = identity.sessionDirectory || identity.projectRoot
      if (!cwd) return
      const snapshot = await gitSnapshot(cwd)
      if (!snapshot) return
      if (snapshot.branch) identity.branch = snapshot.branch
      if (snapshot.head) identity.head = snapshot.head
      const repoKey = identity.project || cwd
      const fingerprint = snapshotFingerprint(snapshot)
      if (fingerprints.get(repoKey) !== fingerprint) {
        fingerprints.set(repoKey, fingerprint)
        await post("/worktracker/api/snapshots", {
          id: fingerprint,
          session: identity.session,
          project: identity.project,
          repo_root: snapshot.repoRoot || cwd,
          branch: snapshot.branch,
          head: snapshot.head,
          dirty: snapshot.dirty,
          status: snapshot.status,
          files: snapshot.files,
          device: identity.device,
          tool: identity.tool,
        })
      }
      const previous = watcher.head(repoKey)
      if (snapshot.head && previous && snapshot.head !== previous) {
        try {
          const commits = await newCommits(cwd, previous, snapshot.branch)
          watcher.observe(repoKey, commits)
          for (const commit of commits) {
            await post("/worktracker/api/commits", {
              ...commit,
              committed_at: commit.committedAt,
              project: identity.project,
              repo_root: snapshot.repoRoot || cwd,
              source: "plugin",
              device: identity.device,
              tool: identity.tool,
            })
          }
          watcher.drain(repoKey)
        } catch {
          /* force-push / unrelated history: wait for the next tick */
        }
      } else if (snapshot.head && !previous) {
        // first sighting: remember HEAD, do not replay old history
        watcher.observe(repoKey, [])
        watcher.drain(repoKey)
      }
    }

    // 1. identity headers on every model request
    await ctx.session.hook("http.request", async (event: any) => {
      const identity = await identityFor(event.sessionID, event.kind)
      if (!identity) return
      const headers = requestHeaders(identity)
      for (const [key, value] of Object.entries(headers)) event.request.headers.set(key, value)
      // keep the snapshot fresh in the background; requests never wait on git
      void observe(identity)
    })

    // 2. tool events: which files an AI step touched (credits commits)
    await ctx.tool.hook("execute.after", async (event: any) => {
      if (event.status !== "completed") return
      const identity = await identityFor(event.sessionID, "primary").catch(() => undefined)
      if (!identity) return
      const files = extractFileChanges(event.tool, event.input)
      await post("/worktracker/api/tool-events", {
        id: event.id,
        session: event.sessionID,
        project: identity.project,
        branch: identity.branch,
        device: identity.device,
        tool: identity.tool,
        tool_name: event.tool,
        files,
      })
      void observe(identity)
    })

    // 3. session activity: keep presence/live view current
    await ctx.session.hook("prompt", async (event: any) => {
      const identity = await identityFor(event.sessionID, "primary").catch(() => undefined)
      if (!identity) return
      await post("/worktracker/api/presence", {
        session: identity.session,
        project_key: identity.project,
        branch: identity.branch,
        device: identity.device,
        tool: identity.tool,
        editor: TOOL,
        status: "active",
      })
      void observe(identity)
    })

    // 4. periodic ticks so idle sessions still report commits made in a terminal
    const controller = new AbortController()
    void (async () => {
      try {
        for await (const event of ctx.event.subscribe({ signal: controller.signal })) {
          const sessionID = (event as { data?: { sessionID?: string } })?.data?.sessionID
          if (sessionID) {
            const identity = await identityFor(sessionID, "primary").catch(() => undefined)
            if (identity) void observe(identity)
          }
        }
      } catch {
        /* host shut down */
      }
    })()

    // 5. keep the model inventory fresh; 0 disables the periodic refresh.
    let timer: ReturnType<typeof setInterval> | undefined
    if (routerOptions.refreshSeconds > 0) {
      timer = setInterval(() => void refreshInventory(), routerOptions.refreshSeconds * 1_000)
      timer.unref?.()
    }

    return async () => {
      if (timer) clearInterval(timer)
      controller.abort()
      await providerRegistration.dispose()
    }
  },
})

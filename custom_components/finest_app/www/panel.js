(() => {
  // HA may inject this classic js_url script more than once (reload / soft
  // navigate). Avoid a named `class FinestPanel` binding — Firefox logs
  // "redeclaration of let FinestPanel" when the same script is evaluated again
  // in some frontend reload paths even inside an IIFE.
  const myVersion = (() => {
    try {
      const src = String(document.currentScript?.src || "");
      return src ? new URL(src, location.href).searchParams.get("v") || "" : "";
    } catch {
      return "";
    }
  })();
  if (
    globalThis.__finestPanelJsLoaded ||
    customElements.get("finest-panel")
  ) {
    // A custom element cannot be redefined, so when a *newer* script lands in
    // a session that already defined <finest-panel> (companion-app webview or
    // a tab kept open across an integration update), the old code would keep
    // rendering forever. Reload once so the new code actually runs; the
    // sessionStorage stamp keeps a misbehaving cache from looping reloads.
    const loadedVersion = globalThis.__finestPanelJsVersion || "";
    if (myVersion && loadedVersion && myVersion !== loadedVersion) {
      try {
        const key = "finestPanelReloadedAt";
        const last = Number(sessionStorage.getItem(key) || 0);
        if (Date.now() - last > 30000) {
          sessionStorage.setItem(key, String(Date.now()));
          location.reload();
        }
      } catch {
        // sessionStorage unavailable — stay on the old UI rather than loop.
      }
    }
    return;
  }
  globalThis.__finestPanelJsLoaded = true;
  globalThis.__finestPanelJsVersion = myVersion;

  // Tab shown for /finest with no sub-route, and the fallback for unknown
  // ones: Home, the page that says whose home this is.
  const DEFAULT_MAIN_TAB = "settings";
// What the integration answers (owner_required) while the home has no owner.
const OWNER_REQUIRED_TEXT = "Choose this home's owner first, on the Home tab of the Finest panel.";
// ws_set_entity_labels_batch takes at most this many names at once
// (_ENTITY_LABELS_BATCH_MAX in __init__.py).
const ENTITY_LABELS_BATCH_MAX = 50;
// The camera relay choice list's "Finest relay, Coming soon." row: shown
// disabled, never a camera relay mode, never sent to the integration.
const CAMERA_RELAY_SOON = "finest-soon";

  // Home Assistant restarts (a Finest update through the add-on or HACS, or a
  // Restart button on this panel) drop its WebSocket; the frontend reconnects
  // by itself. restartWatchStep says what this page does next, from what it
  // can see. Pure, so tests/test_panel_restart_recovery.py runs it in node.
  //   w:    { ours, sawDrop, startedAt }  ours: this page asked for the restart
  //   seen: { now, connected, haState, finestAnswers (null = not asked yet),
  //           servedVersion (?v of the registered panel), loadedVersion }
  // Returns "wait", "probe" (ask Finest whether it answers), "reload" (the
  // new panel code, fresh state) or "refresh" (same code: load the data again).
  // restart-watch-step:start
  const RESTART_SHUTDOWN_GRACE_MS = 90000;
  const restartWatchStep = (w, seen) => {
    if (!seen.connected) return "wait";
    // Asked for a restart and the connection has not dropped yet: Home
    // Assistant checks its configuration and shuts down first. Reloading now
    // would land on a server that is about to go away.
    if (w.ours && !w.sawDrop && seen.now - w.startedAt < RESTART_SHUTDOWN_GRACE_MS) {
      return "wait";
    }
    if (seen.haState && seen.haState !== "RUNNING" && seen.haState !== "STARTING") {
      return "wait";
    }
    if (seen.finestAnswers == null) return "probe";
    if (!seen.finestAnswers) return "wait";
    if (w.ours) return "reload";
    if (seen.servedVersion && seen.loadedVersion && seen.servedVersion !== seen.loadedVersion) {
      return "reload";
    }
    return "refresh";
  };
  // restart-watch-step:end

  // What the "Remote access" card says, from the answer of
  // finest_app/get_remote_tunnel (remote_tunnel/manager.py status()). Pure,
  // so tests/test_panel_finest_remote.py runs it in node. `when(iso)` turns an
  // ISO time into words, `when(iso, "date")` into a date (finestRemoteWhen).
  // `home.registered` is get_home_identity's answer (false: this home is not
  // connected to Finest), or missing while unknown.
  // finest-remote-view:start
  // Short times: today as a time of day ("14:52"), another day as a date and
  // a time without seconds, kind "date" as a date alone.
  const finestRemoteWhen = (iso, kind, now, locale) => {
    const dt = new Date(iso);
    if (Number.isNaN(dt.getTime())) return String(iso);
    const date = { day: "numeric", month: "short", year: "numeric" };
    if (kind === "date") return dt.toLocaleDateString(locale, date);
    const ref = now instanceof Date ? now : new Date();
    const time = { hour: "numeric", minute: "2-digit" };
    if (dt.toDateString() === ref.toDateString()) return dt.toLocaleTimeString(locale, time);
    return dt.toLocaleString(locale, { ...date, ...time });
  };
  // `extra.now` is the time to compare with (a Date or ms; now when missing),
  // `extra.refusedUntil` the retry_at of a change Finest just refused with
  // `cooldown` (set_remote_tunnel), for when the status does not say it.
  const finestRemoteView = (st, when, home = {}, extra = {}) => {
    if (!st || st.hidden) return { hidden: true };
    const nowMs = extra.now instanceof Date ? extra.now.getTime()
      : Number.isFinite(extra.now) ? extra.now : Date.now();
    // A Finest installation: the same name leads to the tunnel instead of
    // the home's public address; its own certificate; no plan needed.
    const inst = st.installation === true;
    const at = (iso) => (iso ? when(iso) : "");
    const day = (iso) => (iso ? when(iso, "date") : "");
    // A time to wait for, said as a time of day, so rounded up to the
    // minute: never earlier than Finest takes the change.
    const atMinute = (ms) => at(new Date(Math.ceil(ms / 60000) * 60000).toISOString());
    const cert = st.certificate || {};
    const sites = Array.isArray(st.sites) ? st.sites : [];
    const siteWords = {
      connected: "connected",
      connecting: "connecting",
      waiting: "trying again shortly",
      draining: "being serviced, trying again shortly",
      not_enabled: "says Finest Remote is not on for this home yet",
      refused: "did not accept this home's connection code",
      error: "refused this home; restart Home Assistant or switch Finest Remote off and on",
      stopped: "not connected",
    };
    const view = {
      hidden: false,
      checked: st.enabled === true,
      switchDisabled: st.enabled !== true && st.entitled !== true,
      card: { title: "Finest Remote", badges: [], meta: "", note: "", tone: "" },
      sites: [],
      certificate: "",
      haUrl: null,
      installation: inst,
      // Off, Finest Direct and Finest Remote (st.remote_modes), where the
      // home is offered the three; null where it has the switch.
      modes: null,
      mode: "",
      confirm: {},
      heading: "Remote access",
      // An own home's Finest Direct port (st.direct), while it is the choice.
      port: null,
      // The port forward to make, said on its own line in the box.
      forward: "",
      // Finest waits a few minutes between changes of mode
      // (st.mode_change): {until, line, refused} while it does, said by the
      // choices; refused when a change was just refused for it.
      cooldown: null,
    };
    const card = view.card;
    const on = st.enabled === true;
    const choices = st.remote_modes && typeof st.remote_modes === "object" ? st.remote_modes : null;
    const mode = choices ? String(st.remote_mode || "") : "";
    const own = st.off_remote_url && typeof st.off_remote_url === "object" ? String(st.off_remote_url.url || "") : "";
    // An own home's Finest Direct port: where the router's port 443 goes.
    const direct = !inst && st.direct && typeof st.direct === "object" ? st.direct : null;
    const port = direct && Number.isInteger(direct.port) ? direct.port : 8443;
    const lan = direct && direct.lan_address ? String(direct.lan_address) : "";
    const forward = `Forward port 443 on your router to ${lan || "this Home Assistant machine"} port ${port}.`;
    const words = { off: "Off", direct: "Finest Direct", proxy: "Finest Remote" };
    if (choices) {
      const reasons = {
        no_public_address: "This home has no public internet address",
        not_available: "Not available yet",
        not_included: "Needs Finest Connect",
        checking: "Checking Finest Connect",
      };
      // Changed a moment ago: Finest takes the next change of mode at
      // `until` (the later of what the status and a refusal said), by this
      // browser's clock. Off is never held back.
      const change = st.mode_change && typeof st.mode_change === "object" ? st.mode_change : {};
      const future = (iso) => {
        const t = iso ? Date.parse(iso) : NaN;
        return Number.isFinite(t) && t > nowMs ? t : null;
      };
      const statusUntil = future(change.next_change_at);
      const refusedUntil = future(extra.refusedUntil);
      const untilMs = Math.max(statusUntil || 0, refusedUntil || 0) || null;
      if (untilMs) {
        const until = untilMs === statusUntil ? change.next_change_at : extra.refusedUntil;
        view.cooldown = {
          until,
          line: `Remote access was changed a moment ago. You can change it again at ${atMinute(untilMs)}.`,
          refused: Boolean(refusedUntil),
        };
      }
      view.heading = "Remote access";
      view.mode = mode;
      view.modes = [
        ["off", "Off", "Finest does not provide remote access for this home. If you have your own (Home Assistant Link, your own domain, Tailscale), the app keeps using it."],
        inst
          ? ["direct", "Finest Direct", "The app reaches this home through its own internet address. This needs a public address and a port forward on the router."]
          : ["direct", "Finest Direct", "The app reaches this home at its Finest address through this home's own internet address. This needs a public address and a port forward on the router."],
        inst
          ? ["proxy", "Finest Remote", "Finest's servers carry the connection, so this needs no port forward or public address."]
          : ["proxy", "Finest Remote", "The app reaches this home at its Finest address through Finest's servers. This needs no port forward or public address."],
      ].map(([id, title, text]) => {
        const c = choices[id] || {};
        // "cooldown" from the status counts only while it runs by this
        // browser's clock, so the choice comes back on time by itself.
        const blocked = c.possible === false && c.reason !== "cooldown";
        const waiting = Boolean(view.cooldown) && id !== "off";
        const disabled = mode !== id && (blocked || waiting);
        const reason = !disabled ? ""
          : blocked ? (reasons[c.reason] || "Not possible now")
          : `Available again at ${atMinute(untilMs)}`;
        return { id, title, text, checked: mode === id, disabled, reason };
      });
      // Asked before a change that can cut people off.
      if (mode !== "off") {
        // Off starts Finest's wait between changes too: say when the home
        // can be switched back on, when Finest has said how long it waits.
        const cooldownSeconds = Number.isInteger(change.cooldown_seconds) && change.cooldown_seconds > 0
          ? change.cooldown_seconds : 0;
        const back = cooldownSeconds
          ? ` You can switch it back on after ${atMinute(Math.max(nowMs + cooldownSeconds * 1000, untilMs || 0))}.`
          : "";
        view.confirm.off = `Turn off remote access from Finest? People will no longer reach this home through its Finest address${st.address ? `, ${st.address}` : ""}. ${
          own
            ? `Away from home the app will use Home Assistant's own remote address, ${own}, instead.`
            : "Home Assistant has no remote address of its own, so the app will have none to use away from home."
        }${back}`;
      }
      if (inst && mode === "proxy") {
        view.confirm.direct = "Switch to Finest Direct? The app will reach this home at its own internet address, which needs a public address and a port forward to this Home Assistant on the router. Without them the app cannot reach it away from home.";
      }
      if (!inst && mode !== "direct") {
        view.confirm.direct = `Switch to Finest Direct? The app will reach this home at its Finest address through this home's own internet address, which needs a public address. ${forward} Home Assistant opens port ${port} on this machine for it. Without the port forward the app cannot reach this home away from home.`;
      }
      if (!inst && mode === "direct") {
        view.port = {
          port,
          min: direct && Number.isInteger(direct.port_min) ? direct.port_min : 1024,
          max: direct && Number.isInteger(direct.port_max) ? direct.port_max : 65535,
          hint: `The port Home Assistant listens on for Finest Direct, from ${
            direct && Number.isInteger(direct.port_min) ? direct.port_min : 1024
          } to ${direct && Number.isInteger(direct.port_max) ? direct.port_max : 65535}${
            direct && Number.isInteger(direct.home_assistant_port) ? `, other than Home Assistant's own ${direct.home_assistant_port}` : ""
          }. The router forwards its port 443 to it.`,
        };
      }
    }
    // Said only while it does not work yet; once it does it is the meta line.
    const later = st.address && !inst
      ? ` This home's address will be ${st.address} once ${mode === "direct" ? "its port is open" : "it is connected"}.`
      : "";
    // Finest Connect is what every Finest plan includes; Finest Direct and Finest Remote
    // are part of (the `remote` service).
    const connect = "Finest Direct and Finest Remote are part of Finest Connect, which comes with a Finest plan. This home has no plan right now. You can get one in the Finest app.";
    // Finest's outside check of Finest Direct (st.reachability, every home):
    // what Finest found when it connected to this home's public address on
    // port 443. null while it has not checked, cannot (an older Finest, or
    // unavailable): then the card says what it said before.
    const reach = st.reachability && typeof st.reachability === "object" ? st.reachability : null;
    const reachLine = () => {
      if (!reach || !reach.code || reach.code === "not_checked") return null;
      const fresh = reach.limited !== true && Number.isFinite(reach.age_seconds) && reach.age_seconds < 120;
      const time = reach.checked_at ? at(reach.checked_at) : "";
      const stamp = !fresh && time ? ` (Finest checked at ${time}.)` : "";
      const again = reach.limited === true ? " Finest can check again later." : "";
      const address = reach.address || (direct && direct.public_address) || "this home's internet address";
      if (reach.reachable === true) {
        const when = fresh || !time ? "just now" : `at ${time}`;
        return {
          ok: true,
          text: inst
            ? `Finest reached this home from the internet ${when}: the Finest add-on answered.${again}`
            : `Finest reached this home from the internet ${when}.${again}`,
        };
      }
      if (reach.stage === "connect") {
        return {
          ok: false,
          text: inst
            ? `Finest could not reach this home at ${address} on port 443. The router must forward port 443 to this Home Assistant, where the Finest add-on answers; whoever installed Finest sets that up.${stamp}${again}`
            : `Finest could not reach this home at ${address} on port 443. Check that your router forwards port 443 to ${lan || "this Home Assistant machine"} port ${port}.${stamp}${again}`,
        };
      }
      if (reach.code === "expired_certificate") {
        return {
          ok: false,
          text: `Finest reached this home, but its certificate has expired, so the app will refuse it. It renews on its own, so press Check again in a few minutes.${stamp}${again}`,
        };
      }
      return {
        ok: false,
        text: inst
          ? `Something other than the Finest add-on answered on port 443 at this home's address, so the router's port forward points elsewhere. Whoever installed Finest can check it.${stamp}${again}`
          : `Something else answered on port 443 at your address: check the port forward's target.${stamp}${again}`,
      };
    };
    // No answer from Finest about the plan yet (entitled null): its own
    // state, not "Not included".
    const checking = st.entitled !== true && st.entitled !== false
      && (st.state === "off" || st.state === "not_included");
    switch (checking ? "checking" : st.state) {
      case "checking":
        card.badges = [["Checking Finest Connect", "warn"]];
        if (on) card.tone = "warn";
        if (choices) card.title = words[mode] || "Off";
        card.note = home.registered === false
          ? "This home is not connected to Finest yet, so Finest cannot say whether it has Finest Connect, which Finest Direct and Finest Remote are part of. Home Assistant connects it on its own once it reaches Finest; the Notifications tab shows the connection."
          : "Finest has not answered yet whether this home has Finest Connect, which Finest Direct and Finest Remote are part of. This home asks every 15 minutes; Check again asks now.";
        if (on) card.note += " Finest Remote is switched on and starts once this home has Finest Connect.";
        break;
      case "off":
        if (!inst && choices) {
          // An own home's Off: Finest provides nothing; the owner's own stays.
          card.title = "Off";
          card.badges = st.remote_mode_pending ? [["Waiting for Finest", "warn"]] : [];
          const away = own
            ? `Away from home the app uses Home Assistant's own remote address, ${own}.`
            : "Home Assistant has no remote address of its own, so the app has none to use away from home. If you set one up (Home Assistant Link, your own domain, Tailscale), the app uses it.";
          if (st.entitled !== true) {
            card.badges = [["Needs Finest Connect", "off"]];
            card.note = `${connect} ${away}`;
          } else {
            card.note = `${st.remote_mode_pending ? "Off; Finest will be told as soon as it can be reached. " : ""}Finest does not provide remote access for this home. ${away}`;
          }
        } else if (inst && mode === "off") {
          // The owner's choice: Finest provides nothing; their own stays.
          card.title = "Off";
          card.badges = st.remote_mode_pending ? [["Waiting for Finest", "warn"]] : [];
          card.note = `${st.remote_mode_pending ? "Off; Finest will be told as soon as it can be reached. " : ""}Finest does not provide remote access for this home. ${
            own
              ? `Away from home the app uses Home Assistant's own remote address, ${own}.`
              : "Home Assistant has no remote address of its own, so the app has none to use away from home. If you set one up (Home Assistant Link, your own domain, Tailscale), the app uses it."
          }`;
        } else if (inst) {
          if (choices) card.title = "Finest Direct";
          card.badges = [["Off", "off"]];
          if (choices) card.badges = [];
          card.note = choices
            ? "The app reaches this home at its own public address. If it has none, or the router cannot forward a port to it, choose Finest Remote: the address stays the same."
            : "The app reaches this home at its own public address. If it has none, or the router cannot forward a port to it, switch Finest Remote on: the address stays the same.";
          const pub = st.public_address;
          if (pub && pub.problem) {
            const addr = pub.address ? ` (${pub.address})` : "";
            card.badges.push(["No public address", "warn"]);
            card.tone = "warn";
            const advice = choices
              ? "We recommend Finest Remote; the address stays the same."
              : "We recommend switching Finest Remote on; the address stays the same.";
            card.note = pub.problem === "cgnat"
              ? `This home's internet address${addr} is shared by its internet provider (carrier-grade NAT), so a port forward cannot reach it. ${advice}`
              : pub.problem === "private"
                ? `This home's internet address${addr} is a private one: it sits behind another router, so a port forward on its own router cannot reach it. ${advice}`
                : `Finest knows no public internet address for this home, so the app may not reach it away from home. ${advice}`;
          }
          const reached = reachLine();
          if (reached) {
            card.note = `${card.note} ${reached.text}`;
            card.badges.push(reached.ok ? ["Reached from the internet", "on"] : ["Not reached from the internet", "warn"]);
            if (!reached.ok && card.tone !== "fail") card.tone = "warn";
            if (reached.ok && !card.tone) card.tone = "ok";
          }
        } else if (st.entitled === true) {
          card.badges = [["Off", "off"]];
          card.note = "Switch it on to reach this home from anywhere in the Finest app.";
        } else {
          card.badges = [["Needs Finest Connect", "off"]];
          card.note = connect;
        }
        break;
      case "not_included":
        card.badges = [["Needs Finest Connect", "warn"]];
        card.tone = "warn";
        if (choices) card.title = words[mode] || card.title;
        card.note = mode === "direct"
          ? "This home no longer has Finest Connect, so Finest Direct's port on this machine is closed. It opens again on its own when this home has a Finest plan again."
          : "This home no longer has Finest Connect, so Finest Remote is not connected. It comes back on its own when this home has a Finest plan again.";
        break;
      case "starting":
        card.badges = [["Starting", "warn"]];
        card.note = "Finest Remote starts once Home Assistant has finished starting.";
        break;
      case "not_connected":
        card.badges = [["Not connected", "warn"]];
        card.tone = "warn";
        card.note = "This home is not connected to Finest yet, so Finest Remote cannot start.";
        break;
      case "not_available":
        card.badges = [["Not available yet", "warn"]];
        card.tone = "warn";
        card.note = "Finest Remote is not available yet. This home asks again every 15 minutes.";
        break;
      case "unreachable":
      case "unexpected_answer":
        card.badges = [["Waiting for Finest", "warn"]];
        card.tone = "warn";
        card.note = "Finest could not be reached to set up this home's address. This home asks again every 15 minutes.";
        break;
      case "cooldown": {
        // Finest Remote chosen here while Finest could not be told; Finest
        // still holds the mode before it and takes the change once its wait
        // is over (mode_change.next_change_at). This home tells it again then.
        const next = st.mode_change && Date.parse(st.mode_change.next_change_at);
        card.badges = [["Waiting for Finest", "warn"]];
        card.tone = "warn";
        card.note = Number.isFinite(next) && next > nowMs
          ? `Remote access was changed a moment ago, so Finest takes Finest Remote at ${atMinute(next)}. This home's Finest address works again from then, and this home tells Finest again on its own.`
          : "Remote access was changed a moment ago, so Finest takes Finest Remote in a moment. This home's Finest address works again from then, and this home tells Finest again on its own.";
        break;
      }
      case "try_later":
        card.badges = [["Waiting for Finest", "warn"]];
        card.tone = "warn";
        card.note = "Finest asked this home to wait before changing its address again. This home asks again every 15 minutes.";
        break;
      case "issuing_certificate":
        if (inst) {
          card.badges = [["Waiting for the certificate", "warn"]];
          card.note = "Finest Remote uses this home's own certificate, which is not there yet. It connects once the certificate is issued; the Installer tab shows its state.";
          break;
        }
        card.badges = [["Getting the certificate", "warn"]];
        card.note = `This home is getting its own certificate for its address. It usually takes a few minutes.${later}`;
        break;
      case "waiting_for_certificate":
        card.badges = [["Waiting for the certificate", "warn"]];
        card.note = `Finest gives out a limited number of new certificates each week. This home's address will be ready after ${at(st.budget_retry_at)}, and it tries again on its own then.${later}`;
        break;
      case "certificate_failed":
        if (inst) {
          card.badges = [["Certificate problem", "fail"]];
          card.tone = "fail";
          card.note = `This home's certificate could not be renewed${cert.last_error ? ` (${cert.last_error})` : ""}. Finest Remote connects once it is; the Installer tab shows its state.`;
          break;
        }
        card.badges = [["No certificate yet", "fail"]];
        card.tone = "fail";
        card.note = `The certificate for this home's address could not be issued yet${cert.last_error ? ` (${cert.last_error})` : ""}. This home tries again on its own.${later}`;
        break;
      case "certificate_unavailable":
        card.badges = [["Cannot get a certificate", "fail"]];
        card.tone = "fail";
        card.note = "This Home Assistant is missing the Python packages acme and josepy, which Finest Remote needs for its certificate. See Settings, Repairs.";
        break;
      case "connecting":
        card.badges = [["Connecting", "warn"]];
        card.note = inst
          ? "Connecting to Finest. Away from home the app reaches this home once a connection is up."
          : later
          ? `Connecting to Finest.${later}`
          : "Connecting to Finest. The app gets this home's address once a connection is up.";
        break;
      case "listening": {
        // An own home's Finest Direct: the port is open here; whether the
        // router forwards to it cannot be seen from inside the home.
        card.badges = [[`Open on port ${port}`, "on"]];
        const pub = direct && direct.public_address ? ` (${direct.public_address})` : "";
        const check = direct && direct.self_check && direct.self_check.ok === false
          ? ` This Home Assistant did not answer on port ${port} itself (${direct.self_check.detail || "no answer"}).`
          : "";
        const lost = st.access_error === "no_public_address"
          ? " Finest sees no public internet address for this home right now, so its Finest address may not lead here."
          : st.access_error
            ? " Finest could not be reached just now to check this home's address; it stays as it was."
            : "";
        if (check || st.access_error === "no_public_address") card.tone = "warn";
        const reached = reachLine();
        if (reached) {
          card.badges.push(reached.ok ? ["Reached from the internet", "on"] : ["Not reached from the internet", "warn"]);
          if (!reached.ok) card.tone = "warn";
          else if (!card.tone) card.tone = "ok";
        }
        card.note = `The app reaches this home at its Finest address through this home's own internet address${pub}.${check}${lost} ${
          reached ? reached.text : (direct && direct.reachability_message) || "Finest can't check this from here: open the app on mobile data to confirm."
        }`;
        view.forward = forward;
        break;
      }
      case "port_in_use":
      case "port_not_allowed":
      case "listen_failed":
        card.badges = [[st.state === "port_in_use" ? "Port in use" : "Port not open", "fail"]];
        card.tone = "fail";
        card.note = `${(direct && direct.error_message) || `Port ${port} could not be opened.`} Choose another port below, then forward port 443 on your router to it.`;
        break;
      case "connected":
        card.badges = [["Connected", "on"]];
        card.tone = "ok";
        card.note = inst
          ? "The Finest app reaches this home through Finest when it is away from home, at the same address as before."
          : "The Finest app reaches this home through Finest when it is away from home.";
        break;
      default:
        card.badges = [[String(st.state || "Unknown"), "warn"]];
    }
    // The choice, as the card's title where the three choices are.
    if (choices && mode === "proxy") card.title = "Finest Remote";
    if (choices && mode === "direct" && !inst) card.title = "Finest Direct";
    // Said once about the last change of mode (Finest cannot do Off yet);
    // Off waiting for Finest is said above.
    if (choices && st.remote_mode_message && !st.remote_mode_pending) {
      card.note = `${card.note} ${st.remote_mode_message}`.trim();
    }
    // An installation that asked to be reached directly again and has no
    // public address: Finest Remote stays on (direct_refused).
    if (inst && on && st.direct_refused) {
      card.badges.push(["No public address", "warn"]);
      if (card.tone !== "fail") card.tone = "warn";
      card.note += choices
        ? " This home has no public internet address, so the app cannot reach it directly. Remote access stays Finest Remote until it has one."
        : " This home has no public internet address, so the app cannot reach it directly. Finest Remote stays on and remains the way the app reaches this home until it has one.";
    }
    // The address is shown as the card's address only while it works.
    if (st.address && (on || mode === "direct") && st.serving === true) card.meta = st.address;
    // Sites only once there is something to connect: a certificate, and
    // Finest Remote on its way up or up (not while the plan is unknown or
    // lost, nor before the certificate).
    const upOrComing = on && cert.present === true && (st.state === "connecting" || st.state === "connected");
    if (upOrComing) {
      // Sites by position: the door names are Finest's, not the customer's;
      // the name stays in the tooltip for support.
      view.sites = sites.map((s, i) => {
        const host = String(s.server || "").replace(/:443$/, "");
        let words = siteWords[s.state] || String(s.state || "");
        if (s.state === "waiting" && s.retry_at) words = `trying again at ${at(s.retry_at)}`;
        if (s.state === "error" && (s.last_reason === "version" || s.last_reason === "protocol")) {
          words = "does not accept this version of Finest; update the Finest integration";
        }
        return { text: `Site ${i + 1}: ${words}`, title: host };
      });
    }
    const portStates = ["listening", "port_in_use", "port_not_allowed", "listen_failed"];
    if ((upOrComing || (mode === "direct" && cert.present === true && portStates.includes(st.state))) && cert.not_after) {
      const days = cert.days_remaining;
      view.certificate = Number.isInteger(days) && days >= 0
        ? `Certificate valid for about ${days} ${days === 1 ? "day" : "days"} (until ${day(cert.not_after)}); it renews on its own.`
        : `Certificate valid until ${day(cert.not_after)}; it renews on its own.`;
    }
    // Home Assistant's own remote address (Settings, System, Network), which
    // Finest Remote and Finest Direct leave alone unless the owner asks
    // (finest_app/set_remote_tunnel_ha_url). An installation's already is
    // its e- name: nothing to offer.
    if (inst) return view;
    const haUrl = String(st.ha_external_url || "");
    const previous = st.ha_previous_external_url;
    const remembered = typeof previous === "string";
    // The Finest address works: Finest Remote connected, or Finest Direct's
    // port open.
    const working = st.state === "connected" || st.state === "listening";
    if (st.ha_external_url_matches === true) {
      view.haUrl = {
        line: working
          ? "Home Assistant's remote address is the Finest address."
          : mode === "direct"
            ? "Home Assistant's remote address is still the Finest address, which does not work while Finest Direct's port is not open."
            : mode === "off"
              ? "Home Assistant's remote address is still the Finest address, which does not work while remote access from Finest is off."
              : "Home Assistant's remote address is still the Finest address, which does not work while Finest Remote is not connected.",
        action: "",
        button: "",
        confirm: "",
      };
      if (remembered && previous) {
        view.haUrl.action = "restore";
        view.haUrl.button = "Put the old address back";
        view.haUrl.confirm = `Put Home Assistant's remote address back to ${previous}? Links Home Assistant sends, such as in notifications, use that address again.`;
      } else if (remembered) {
        // It had none before: putting it back clears it.
        view.haUrl.action = "restore";
        view.haUrl.button = "Clear Home Assistant's remote address";
        view.haUrl.confirm = "Clear Home Assistant's remote address? It had none before it was set to the Finest address. Links Home Assistant sends, such as in notifications, then have no remote address.";
      }
    } else if (working && st.address) {
      const before = remembered ? previous : haUrl;
      view.haUrl = {
        line: haUrl
          ? `Home Assistant's remote address is ${haUrl}.`
          : "Home Assistant's remote address is not set.",
        action: "use",
        button: "Use the Finest address in Home Assistant",
        confirm: `Set Home Assistant's remote address (Settings, System, Network) to ${st.address}? Links Home Assistant sends, such as in notifications, and other integrations will use it. ${
          before
            ? `The address it had before, ${before}, is remembered so you can put it back, and ${choices ? "choosing Off" : "switching Finest Remote off"} puts it back too.`
            : `Home Assistant has no remote address now; ${choices ? "choosing Off" : "switching Finest Remote off"} clears it again, and so does a button here.`
        } The local address does not change.`,
      };
    }
    return view;
  };
  // finest-remote-view:end
  const RESTART_WATCH_POLL_MS = 2000;
  // A dropped connection that comes back within this is a blip, not a restart.
  const RESTART_BANNER_DELAY_MS = 2000;
  // A loader whose last ask failed is not asked again by a render for this
  // long. While Home Assistant restarts every call fails at once, and each
  // failed load re-renders, which starts the load again: without the pause
  // that cycle never hands control back to the browser and the tab freezes.
  const LOAD_RETRY_PAUSE_MS = 5000;
  const RESTART_PROBE_TIMEOUT_MS = 8000;
  const RESTART_SLOW_MS = 3 * 60000;
  const RESTART_GIVE_UP_MS = 15 * 60000;
  const CONNECTION_LOST_TEXT =
    "Home Assistant can't be reached right now. If it is restarting, this page comes back by itself.";

  // Devices & names is one tab in the bar with two pages under it: Devices
  // (what the app shows and what it calls it) and the Starting dashboard.
  const DEVICES_SUB_TABS = ["related", "dashboard"];

  const FinestPanel = class extends HTMLElement {
  constructor() {
    super();
    this.attachShadow({ mode: "open" });
    this._mainTab = DEFAULT_MAIN_TAB;
    this._peopleStatusFilter = "all";
    this._inviteModalMode = null; // "invite" | "edit" | null
    this._inviteQrName = ""; // who the invite QR popup is for
    this._editPersonId = "";
    this._haRoute = null;
    this._routingReady = false;
    this._routeListenerBound = false;
    this._slots = [];
    this._dashboard = null;
    this._inviteResult = null;
    this._busy = false;
    this._error = "";
    this._slotsLoading = false;
    this._slotsDirty = false;
    this._dashboardLoading = false;
    this._settingsTouched = false;
    this._settingsSaving = false;
    this._areas = [];
    this._areasLoading = false;
    // Appliance cycle (system automations).
    this._sysAutoDefs = [];
    this._sysAutoRows = [];
    this._sysAutoLoaded = false;
    this._sysAutoLoading = false;
    this._sysAutoBusy = false;
    this._sysAutoDraft = null;
    this._sysAutoDraftSlug = null;
    this._sysAutoAdvancedOpen = false;
    this._sysAutoMessagesOpen = false;
    this._applianceCalibrating = false;
    this._applianceCalibrationNote = "";
    // Doorbell diagnostics: one doorbell at a time, opened by its Check button.
    this._doorbellDiagSlug = "";
    this._doorbellDiag = null;
    this._doorbellDiagLoading = false;
    this._doorbellDiagError = "";
    this._doorbellTesting = false;
    this._doorbellTestResult = null;
    this._translationCatalog = null;
    this._translationLoading = false;
    this._translationReloadAgain = false;
    this._translationCanEdit = false;
    this._translationDirty = new Map();
    this._translationSaving = false;
    this._translationPreviewTimers = new Map();
    this._translationFlushTimer = null;
    // Which language the Devices page names things in; resolved on first use
    // (_namesLocale).
    this._translationLocale = null;
    this._deviceGroupCatalog = null;
    this._relatedVisibilityCatalog = null;
    this._relatedVisibilityLoading = false;
    this._relatedVisibilitySaving = false;
    this._relatedVisibilityDirty = false;
    this._relatedVisibilitySelected = new Set();
    this._relatedVisibilityEnabledDevices = new Set();
    this._relatedPrimaryEntityByDeviceId = new Map();
    this._relatedVisibilityAutomationExcludes = new Set();
    this._relatedVisibilityExpandedDevices = new Set();
    this._relatedVisibilityLoadingDevices = new Set();
    this._relatedVisibilityQuery = "";
    this._relatedManualEntitiesText = "";
    this._relatedManualEntitiesTouched = false;
    this._helperVisibilityCatalog = [];
    this._helperVisibilitySelected = new Set();
    this._relatedAggregateIndex = null;
    this._relatedVisibilityCatalogByDeviceId = new Map();
    this._relatedRenderFrame = null;
    this._relatedSearchTimer = null;
    this._relatedAvailabilityFrame = null;
    // Devices page: saves on every change, so it needs to know whether the
    // lists it would send were really loaded, and what changed mid-save.
    this._relatedVisibilityReady = false;
    this._relatedVisibilityChangeSeq = 0;
    this._relatedSaveTimer = null;
    this._devicesSaveFailed = new Set();
    this._devicesSavedAt = 0;
    this._devicesSavedTimer = null;
    this._devicesFilter = "all";
    this._devicesRoom = "";
    this._devicesRenderPending = false;
    this._devicesAddOpen = false;
    this._devicesAddError = "";
    this._devicesAddDraft = "";
    // A switch just turned on keeps showing on while its entities load.
    this._devicesSwitchPending = new Map();
    this._devicesTemplateSortMode = null;
    this._devicesTemplateSortLoading = false;
    this._dashboardTemplate = null;
    this._dashboardTemplateDraft = null;
    this._dashboardTemplateSources = null;
    this._dashboardTemplateLoading = false;
    this._dashboardTemplateSaving = false;
    this._dashboardTemplateDirty = false;
    this._dashboardTemplateSearch = "";
    this._dashboardTemplateEventsBound = false;
    this._dashboardTemplateDrag = null;
    this._dashboardTemplatePointerDrag = null;
    this._dashboardTemplateCardPointerMove = null;
    this._dashboardTemplateCardPointerUp = null;
    this._dashboardTemplateCardPointerCancel = null;
    this._dashboardTemplateSectionPointerDrag = null;
    this._dashboardTemplateSectionPointerMove = null;
    this._dashboardTemplateSectionPointerUp = null;
    this._dashboardTemplateSectionPointerCancel = null;
    this._dashboardTemplatePreviewTab = "1";
    this._dashboardTemplatePreviewSortMode = "room";
    this._dashboardTemplateAddSlot = null;
    this._dashboardTemplateUndoStack = [];
    this._dashboardTemplateRenderedSectionOrderByMode = { room: [], device: [] };
    this._configBackups = [];
    this._configBackupScopes = [];
    this._configBackupsLoading = false;
    this._configBackupDiff = null;
    this._configBackupDiffLoading = false;
    this._configBackupRestoreBusy = false;
    this._configBackupModal = { backupId: "", scope: "full" };
    this._configBackupSettings = {
      enabled: true,
      max_automated_backups: 7,
      schedule_hour: 1,
      schedule_minute: 0,
      cloud_upload_enabled: false,
    };
    this._configBackupCloudPolicy = {
      stats_configured: false,
      upload_allowed: null,
      ok: false,
    };
    this._configBackupSettingsSaving = false;
    this._configBackupSettingsTouched = false;
    this._configBackupManualBusy = false;
    this._statsSettings = null;
    this._statsSettingsLoading = false;
    this._statsSettingsSaving = false;
    this._statsSettingsTesting = false;
    this._statsSettingsTouched = false;
    this._statsTestResult = null;
    this._webrtcSettings = null;
    this._webrtcCoturn = null;
    this._webrtcSettingsLoading = false;
    this._webrtcSettingsSaving = false;
    this._webrtcSettingsTouched = false;
    this._webrtcLastSave = null;
    this._webrtcRestartRequired = false;
    this._webrtcAccessReady = null;
    this._webrtcDerivedFromAccess = null;
    this._accessSnapshot = null;
    this._accessAddons = null;
    this._accessLoading = false;
    this._accessEnsuring = false;
    this._accessStarting = null;
    this._accessRefetching = false;
    this._accessPendingCoreChange = false;
    this._accessProvisionedAt = "";
    this._accessMessage = "";
    this._accessFormDefaults = {};
    this._accessCanStart = null;
    this._accessWanIpTouched = false;
    this._accessAndroidCertsTouched = false;
    this._accessAndroidCertsSaving = false;
    this._pushCredentials = null;
    this._pushCredentialsLoading = false;
    this._pushCredentialsBusy = false;
    this._pushCredentialsMessage = "";
    this._pushCredentialsError = "";
    this._integrationReleases = null;
    this._integrationRollback = null;
    this._integrationUpdatesLoading = false;
    this._integrationUpdatesBusy = false;
    this._integrationUpdatesStatus = "";
    this._integrationUpdatesFailed = false;
    this._integrationRestartRequired = false;
    this._entityRegistryCache = null;
    this._entityRegistryCacheLoading = false;
    this._iconHydrateRetry = null;
    this._iconHydrateFrame = null;
    this._form = {
      inviteMode: "new",
      inviteSlot: "",
      inviteDisplayName: "",
      inviteUsername: "",
      inviteKind: "guest",
      inviteLocalOnly: true,
      inviteShareAllResidents: false,
      inviteResidents: "",
      invitePermissionsAll: false,
      inviteDomains: "",
      inviteEntities: "",
      inviteAreas: "",
      inviteDoors: "",
      inviteIndefinite: true,
      inviteLifetimeUnit: "days",
      inviteLifetimeValue: "7",
      inviteShareLocation: false,
      inviteVoice: false,
    };
    this._editVoiceOriginal = null;
  }

  set hass(hass) {
    this._hass = hass;
    if (this.isConnected) this._bindConnectionWatch();
    if (hass?.entities && typeof hass.entities === "object") {
      const map = new Map();
      for (const [entityId, row] of Object.entries(hass.entities)) {
        const id = String(entityId || "").trim().toLowerCase();
        if (id) map.set(id, row);
      }
      if (map.size > 0) this._entityRegistryCache = map;
    }
    this._scheduleUpdate();
    this._scheduleActiveIconHydration();
    if (this._mainTab === "related" && this._relatedVisibilityCatalog) {
      this._scheduleRelatedAvailabilityRefresh();
    }
  }

  /** HA path route for this panel, e.g. `{ prefix: "/finest", path: "/related" }`. */
  set route(route) {
    const prevPath = this._haRoute?.path;
    const prevPrefix = this._haRoute?.prefix;
    this._haRoute = route || null;
    if (!this._routingReady) return;
    if (
      this._haRoute &&
      this._haRoute.path === prevPath &&
      this._haRoute.prefix === prevPrefix
    ) {
      return;
    }
    this._onHaRouteChanged();
  }

  get route() {
    return this._haRoute;
  }

  connectedCallback() {
    this._bindRouteListener();
    this._routingReady = true;
    this._applyRouteFromLocation({ syncUrl: false });
    this._scheduleUpdate();
    this._bindConnectionWatch();
    // Put back after HA detached it (a hidden tab, its loading screen) while
    // a restart was being watched: carry on watching.
    if (this._restartWatch) this._scheduleRestartWatch(0);
  }

  disconnectedCallback() {
    this._routingReady = false;
    this._unbindRouteListener();
    this._unbindConnectionWatch();
    if (this._restartWatch?.timer != null) {
      clearTimeout(this._restartWatch.timer);
      this._restartWatch.timer = null;
    }
    this._dashboardLoading = false;
    this._slotsLoading = false;
    if (this._finestRemoteTimer) {
      clearTimeout(this._finestRemoteTimer);
      this._finestRemoteTimer = null;
    }
    if (this._relatedRenderFrame != null) {
      cancelAnimationFrame(this._relatedRenderFrame);
      this._relatedRenderFrame = null;
    }
    if (this._relatedSearchTimer != null) {
      clearTimeout(this._relatedSearchTimer);
      this._relatedSearchTimer = null;
    }
    if (this._relatedAvailabilityFrame != null) {
      cancelAnimationFrame(this._relatedAvailabilityFrame);
      this._relatedAvailabilityFrame = null;
    }
    if (this._iconHydrateFrame != null) {
      cancelAnimationFrame(this._iconHydrateFrame);
      this._iconHydrateFrame = null;
    }
    this._finishTemplateCardPointerDrag(false);
    this._finishTemplateSectionPointerDrag(false);
  }

  _scheduleActiveIconHydration() {
    if (this._iconHydrateFrame != null) return;
    this._iconHydrateFrame = requestAnimationFrame(() => {
      this._iconHydrateFrame = null;
      const root = this._root();
      if (!root) return;
      if (this._dashboardTemplatePointerDrag || this._dashboardTemplateSectionPointerDrag) return;
      const targetIds =
        this._mainTab === "dashboard"
          ? ["dashboard-template-root"]
          : this._mainTab === "related"
            ? ["related-root"]
            : [];
      if (!targetIds.length) return;
      for (const id of targetIds) {
        const box = root.getElementById(id);
        if (!box?.isConnected) continue;
        this._hydrateRelatedIconSlots(box);
      }
    });
  }

  _hasShellDom() {
    return Boolean(this._root()?.getElementById("main-tab-settings"));
  }

  _mainTabs() {
    return [
      "settings",
      "installer",
      "relay",
      "push",
      "backups",
      "people",
      "dashboard",
      "related",
      "appliances",
      "voice",
    ];
  }

  _panelUrlPrefix() {
    const fromHa = String(this._haRoute?.prefix || "").replace(/\/$/, "");
    if (fromHa) return fromHa;
    if (typeof location === "undefined") return "/finest";
    const parts = String(location.pathname || "")
      .split("/")
      .filter(Boolean);
    return parts[0] ? `/${parts[0]}` : "/finest";
  }

  _pathForState(mainTab = this._mainTab) {
    const tab = this._mainTabs().includes(mainTab) ? mainTab : DEFAULT_MAIN_TAB;
    return `/${tab}`;
  }

  _parseRoutePath(path) {
    const raw = String(path || "")
      .replace(/^#/, "")
      .trim();
    const parts = raw.split("/").map((p) => p.trim()).filter(Boolean);
    let head = parts[0] || DEFAULT_MAIN_TAB;
    // Legacy routes from People / Invitations / QR split.
    if (head === "invitations" || head === "qr") head = "people";
    // Names are edited on the Devices page now.
    if (head === "translations") head = "related";
    const mainTab = this._mainTabs().includes(head) ? head : DEFAULT_MAIN_TAB;
    return { mainTab };
  }

  _readRouteTailPath() {
    if (typeof location !== "undefined") {
      // Migrate legacy hash routes (#related → /finest/related).
      const hash = String(location.hash || "").replace(/^#/, "").trim();
      if (hash) return `/${hash.replace(/^\/+/, "")}`;
    }
    // Prefer HA-provided routeTail.path (/related, /qr/invites, "").
    if (this._haRoute && typeof this._haRoute.path === "string" && this._haRoute.path) {
      return this._haRoute.path;
    }
    if (typeof location === "undefined") return "";
    const prefix = this._panelUrlPrefix();
    const pathname = String(location.pathname || "");
    if (pathname === prefix || pathname === `${prefix}/`) return "";
    if (pathname.startsWith(`${prefix}/`)) return pathname.slice(prefix.length);
    return "";
  }

  _navigateHa(path, { replace = true } = {}) {
    if (!this._routingReady || !this.isConnected) return;
    if (typeof history === "undefined" || typeof window === "undefined") return;
    const next = String(path || "/");
    const search = typeof location !== "undefined" ? location.search || "" : "";
    const url = `${next}${search}`;
    const cur =
      typeof location !== "undefined" ? `${location.pathname}${location.search}` : "";
    if (cur === url && !location.hash) return;
    if (replace) {
      history.replaceState(
        history.state && history.state.root ? { root: true } : history.state,
        "",
        url
      );
    } else {
      history.pushState(null, "", url);
    }
    window.dispatchEvent(
      new CustomEvent("location-changed", {
        detail: { replace },
        bubbles: true,
        composed: true,
      })
    );
  }

  _writeRouteToLocation({ replace = true } = {}) {
    if (!this._routingReady || !this.isConnected) return;
    const path = this._pathForState();
    this._navigateHa(`${this._panelUrlPrefix()}${path}`, { replace });
  }

  _applyRouteFromLocation({ syncUrl = true } = {}) {
    const tail = this._readRouteTailPath();
    const { mainTab } = this._parseRoutePath(tail);
    // Decided on the first route only: the panel writes its tab into the URL
    // straight away, and that echo must not read as "Home was asked for".
    const empty = !String(tail || "").replace(/^[#/]+/, "").trim();
    if (this._landedOnDefaultTab === undefined) this._landedOnDefaultTab = empty;
    else if (!empty && mainTab !== DEFAULT_MAIN_TAB) this._landedOnDefaultTab = false;
    this._mainTab = mainTab;
    if (syncUrl) this._writeRouteToLocation({ replace: true });
  }

  _onHaRouteChanged() {
    if (!this._routingReady) return;
    const prevMain = this._mainTab;
    // Read only — never navigate here. Navigating while HA is pushing a new
    // route property remounts/tears down the panel (blank gray screen).
    this._applyRouteFromLocation({ syncUrl: false });
    if (this._mainTab === prevMain) return;
    if (!this._hasShellDom()) {
      this._scheduleUpdate();
      return;
    }
    this._syncMainUi();
    this._renderActiveMainTab();
    this._primeMainTabData(this._mainTab);
  }

  _onRouteChange = () => {
    this._onHaRouteChanged();
  };

  _bindRouteListener() {
    // Route updates normally arrive via the `route` property from HA. Keep a
    // popstate fallback for odd cases where the property lags behind.
    if (this._routeListenerBound || typeof window === "undefined") return;
    window.addEventListener("popstate", this._onRouteChange);
    this._routeListenerBound = true;
  }

  _unbindRouteListener() {
    if (!this._routeListenerBound || typeof window === "undefined") return;
    window.removeEventListener("popstate", this._onRouteChange);
    this._routeListenerBound = false;
  }

  _primeMainTabData(tab) {
    if (tab === "settings" && !this._dashboardLoading) {
      void this._loadDashboard();
    }
    // Remote access sits on the Remote tab, above the camera relay.
    if (tab === "relay") void this._loadFinestRemote();
    if (tab === "settings" || tab === "relay" || tab === "installer") {
      // Notes about changes Finest made (a restart to finish, a default that
      // changed) and, on installations, the settings Finest set.
      void this._loadHaChanges();
    }
    if (tab === "push") {
      void this._loadPushCredentials(false);
      if (!this._dashboard && !this._dashboardLoading) void this._loadDashboard();
    }
    if (tab === "backups" && !this._configBackupsLoading) {
      void this._loadConfigBackups(false);
    }
    if (tab === "relay" || tab === "installer") {
      if (!this._statsSettingsLoading) void this._loadStatsSettings(false);
      // Not under the settings guard: every render applies the install mode,
      // which starts the settings load, so it is usually still in flight when
      // Access opens and the release list was never asked for ("No versions
      // available" until the tab was opened a second time). The loader has its
      // own in-flight guard, and _loadStatsSettings asks again once it knows
      // this is an installation.
      void this._loadIntegrationUpdates(false);
      if (!this._accessLoading) void this._loadNestfiAccess(false);
    }
    if (tab === "relay" || tab === "installer") {
      if (!this._cameraRelayLoading) void this._loadCameraRelay(false);
      if (!this._isOwnHome() && !this._webrtcSettingsLoading) {
        void this._loadWebRtcSettings(false);
      }
    }
    if (tab === "voice" && !this._voiceLoading) {
      void this._loadVoiceSettings(false);
    }
    if (tab === "people") {
      this._ensureInviteFormAux();
      if (!this._slotsLoading) void this._loadSlots();
    }
    if (tab === "dashboard" && !this._dashboardTemplateDraft && !this._dashboardTemplateLoading) {
      void this._loadDashboardTemplate(false);
    }
    if (tab === "related") {
      // One page: what the app shows, what it calls it, and the tile preview
      // for the sort the starting dashboard uses.
      this._ensureRelatedVisibilityCatalog();
      this._ensureTranslationCatalog();
      void this._ensureDevicesPreviewSort();
      void this._ensureDevicesAreas();
    }
    if (tab === "appliances" && !this._sysAutoLoading) {
      void this._loadSystemAutomations();
      // The recipient picker draws on the People payload, which otherwise only
      // loads when that tab is opened first.
      if (!this._dashboardLoading && !this._dashboard) void this._loadDashboard();
    }
  }

  _scheduleUpdate() {
    queueMicrotask(() => this._updatePanel());
    if (!this._hass && this.isConnected) {
      let attempts = 0;
      const waitForHass = () => {
        if (!this.isConnected || this._hass) {
          this._updatePanel();
          return;
        }
        if (attempts++ < 120) {
          requestAnimationFrame(waitForHass);
        }
      };
      requestAnimationFrame(waitForHass);
    }
  }

  _updatePanel() {
    if (!this._hass || !this.isConnected) return;
    const needsMount = !this._hasShellDom();
    if (needsMount) {
      this._applyRouteFromLocation({ syncUrl: false });
      this._mountShell();
      this._loadDashboard();
      void this._loadHomeHead();
      if (!this._slotsLoading && this._slots.length === 0) {
        this._loadSlots();
      }
    }
    this._syncMainUi();
    if (needsMount) {
      this._renderActiveMainTab();
      this._primeMainTabData(this._mainTab);
      // Normalize /finest → /finest/settings only after the shell exists.
      this._writeRouteToLocation({ replace: true });
    }
  }

  async _call(type, data = {}) {
    try {
      return await this._hass.callWS({ type, ...data });
    } catch (e) {
      // A call cut off by a dropped connection rejects with {error: {code: 3}},
      // one sent while it is down with a bare 3; on screen those read
      // "[object Object]" and "3".
      if (e === 3 || e?.error?.code === 3) throw new Error(CONNECTION_LOST_TEXT);
      throw e;
    }
  }

  _username() {
    return this._hass?.user?.name || "";
  }

  _root() {
    return this.shadowRoot;
  }

  _captureFormState() {
    const root = this._root();
    if (!root) return { ...this._form };
    const val = (id, fallback = "") => {
      const el = root.getElementById(id);
      return el ? el.value : fallback;
    };
    const checked = (id, fallback = false) => {
      const el = root.getElementById(id);
      return el ? el.checked : fallback;
    };
    const multi = (id) => {
      const el = root.getElementById(id);
      if (!el) return [];
      return [...el.selectedOptions].map((o) => o.value).filter(Boolean);
    };
    const inviteMode =
      this._inviteModalMode === "edit"
        ? "existing"
        : this._inviteModalMode === "invite"
          ? "new"
          : this._form.inviteMode || "new";
    return {
      ...this._form,
      inviteMode,
      inviteSlot: this._editPersonId || this._form.inviteSlot || "",
      inviteDisplayName: val("invite-display-name", this._form.inviteDisplayName),
      inviteUsername: val("invite-username", this._form.inviteUsername),
      inviteKind: val("invite-kind", this._form.inviteKind),
      inviteLocalOnly: checked("invite-local-only", this._form.inviteLocalOnly),
      inviteShareAllResidents: checked(
        "invite-share-all-residents",
        this._form.inviteShareAllResidents
      ),
      inviteResidents: multi("invite-residents").join(","),
      invitePermissionsAll: checked(
        "invite-permissions-all",
        this._form.invitePermissionsAll
      ),
      inviteDomains: val("invite-domains", this._form.inviteDomains),
      inviteEntities: val("invite-entities", this._form.inviteEntities),
      inviteAreas: multi("invite-areas").join(","),
      inviteDoors: multi("invite-doors").join(","),
      inviteIndefinite: checked("invite-indefinite", this._form.inviteIndefinite),
      inviteNewEnd: checked("invite-new-end", this._form.inviteNewEnd),
      inviteLifetimeUnit: val("invite-lifetime-unit", this._form.inviteLifetimeUnit),
      inviteLifetimeValue: val("invite-lifetime-value", this._form.inviteLifetimeValue),
      inviteShareLocation: checked(
        "invite-share-location",
        this._form.inviteShareLocation
      ),
      inviteVoice: checked("invite-voice", this._form.inviteVoice),
    };
  }

  _parseTokenList(text) {
    return String(text || "")
      .split(/[\n,]+/)
      .map((s) => s.trim())
      .filter(Boolean);
  }

  _buildInviteAccessPayload() {
    const f = this._form;
    const rawKind = f.inviteKind || "guest";
    const isPrivileged = rawKind === "owner" || rawKind === "co_owner";
    const kind =
      rawKind === "resident" || isPrivileged ? "resident" : "guest";
    const inviteKindOut =
      rawKind === "owner" || rawKind === "co_owner" || rawKind === "resident"
        ? rawKind
        : "guest";
    let allowedResidents = [];
    if (!isPrivileged && kind === "guest") {
      if (f.inviteShareAllResidents) {
        allowedResidents = ["__all__"];
      } else if (f.inviteResidents) {
        allowedResidents = f.inviteResidents.split(",").filter(Boolean);
      }
    }
    const domains = this._parseTokenList(f.inviteDomains).map((d) =>
      d.toLowerCase()
    );
    // Doors are single devices to the integration (the doorbell's ringing
    // sensor, by name); the panel just keeps them in a list of their own.
    const doors = f.inviteDoors ? f.inviteDoors.split(",").filter(Boolean) : [];
    const entities = [
      ...this._parseTokenList(f.inviteEntities).filter(
        (e) => !this._isDoorEntityId(e)
      ),
      ...doors,
    ];
    const areas = f.inviteAreas ? f.inviteAreas.split(",").filter(Boolean) : [];
    const payload = {
      invite_kind: inviteKindOut,
      local_access_only: isPrivileged ? false : Boolean(f.inviteLocalOnly),
      permissions_mode:
        isPrivileged || f.invitePermissionsAll ? "all" : "scoped",
      allowed_domains: isPrivileged ? [] : domains,
      allowed_entity_ids: isPrivileged ? [] : entities,
      // Always sent, so taking the last room away saves too.
      allowed_area_ids: isPrivileged ? [] : areas,
      is_indefinite_lifetime: isPrivileged
        ? true
        : Boolean(f.inviteIndefinite),
    };
    if (kind === "guest") {
      payload.people_shown_on_map = allowedResidents;
    }
    if (!isPrivileged && kind === "guest" && !f.inviteIndefinite) {
      payload.lifetime_unit = f.inviteLifetimeUnit || "days";
      payload.lifetime_value = Math.max(
        1,
        parseInt(f.inviteLifetimeValue || "1", 10) || 1
      );
    }
    if (kind === "guest") {
      payload.view_others_location_history = Boolean(f.inviteShareLocation);
      if (allowedResidents.length > 0) {
        payload.show_resident_list = true;
        payload.show_guest_list = true;
      }
    }
    return payload;
  }

  _residentPickerOptions() {
    const d = this._dashboard;
    if (!d) return [];
    const seen = new Set();
    const out = [];
    const add = (row) => {
      const pid = String(row?.person_entity_id || "").trim();
      if (!pid.startsWith("person.") || seen.has(pid)) return;
      seen.add(pid);
      const label =
        row.friendly_name ||
        row.display_name ||
        row.username ||
        this._fmtEntity(pid);
      out.push({ id: pid, label });
    };
    for (const row of d.owners || []) add(row);
    for (const row of d.co_owners || []) add(row);
    for (const row of d.invitations || []) {
      const userType = String(row?.user_type || "").toLowerCase();
      const username = String(row?.username || "").trim().toLowerCase();
      const guestSlot = /^guest\d+$/.test(username);
      if (userType === "resident" || (!userType && !guestSlot)) add(row);
    }
    out.sort((a, b) => a.label.localeCompare(b.label));
    return out;
  }

  _fillResidentPicker() {
    const root = this._root();
    const select = root?.getElementById("invite-residents");
    if (!select) return;
    const f = this._form;
    const selected = new Set(
      (f.inviteResidents || "").split(",").filter(Boolean)
    );
    select.innerHTML = "";
    for (const opt of this._residentPickerOptions()) {
      const el = document.createElement("option");
      el.value = opt.id;
      el.textContent = `${opt.label} (${this._fmtEntity(opt.id)})`;
      el.selected = selected.has(opt.id);
      select.appendChild(el);
    }
  }

  async _loadAreas() {
    if (!this._hass || this._areas.length || this._areasLoading) return;
    this._areasLoading = true;
    try {
      const areas = await this._hass.callWS({ type: "config/area_registry/list" });
      this._areas = Array.isArray(areas) ? areas : [];
    } catch {
      this._areas = [];
    } finally {
      this._areasLoading = false;
    }
  }

  _fillAreaPicker() {
    const root = this._root();
    const select = root?.getElementById("invite-areas");
    if (!select) return;
    const selected = new Set(
      (this._form.inviteAreas || "").split(",").filter(Boolean)
    );
    select.innerHTML = "";
    for (const area of this._areas) {
      const id = String(area.area_id || area.id || "").trim();
      if (!id) continue;
      const el = document.createElement("option");
      el.value = id;
      el.name = id;
      el.textContent = String(area.name || id);
      el.selected = selected.has(id);
      select.appendChild(el);
    }
  }

  /** A doorbell's door: its ringing sensor, which is what a member's device
   *  list holds for it (ws_system_automations._doorbell_unlock_allowed). */
  _isDoorEntityId(entityId) {
    return /^binary_sensor\.finest_doorbell_.+_ringing$/.test(
      String(entityId || "").trim().toLowerCase()
    );
  }

  /** The doors on this home, from list_people_admin_dashboard. */
  _doors() {
    const doors = this._dashboard?.doors;
    return Array.isArray(doors) ? doors : [];
  }

  _fillDoorPicker() {
    const root = this._root();
    const select = root?.getElementById("invite-doors");
    if (!select) return;
    const selected = new Set(
      (this._form.inviteDoors || "").split(",").filter(Boolean)
    );
    const doors = this._doors();
    select.innerHTML = "";
    const known = new Set();
    for (const door of doors) {
      const id = String(door.entity_id || "").trim();
      if (!id) continue;
      known.add(id);
      const el = document.createElement("option");
      el.value = id;
      el.textContent = String(door.name || id);
      el.selected = selected.has(id);
      select.appendChild(el);
    }
    // A door they were given whose doorbell is gone: still listed, so saving
    // does not drop it silently.
    for (const id of selected) {
      if (known.has(id)) continue;
      const el = document.createElement("option");
      el.value = id;
      el.textContent = id;
      el.selected = true;
      select.appendChild(el);
    }
    const section = root?.getElementById("invite-doors-section");
    if (section) section.hidden = doors.length === 0 && selected.size === 0;
  }

  _applySlotToInviteForm(slot) {
    if (!slot || typeof slot !== "object") return;
    const kind =
      String(slot.user_type || slot.invite_kind || "guest").toLowerCase() ===
      "resident"
        ? "resident"
        : "guest";
    const residents = (slot.people_shown_on_map || []).map(String);
    this._form = {
      ...this._form,
      inviteDisplayName: String(slot.display_name || "").trim(),
      inviteUsername: String(slot.username || "").trim(),
      inviteKind: kind,
      inviteLocalOnly: slot.local_access_only === true,
      inviteShareAllResidents: residents.includes("__all__"),
      inviteResidents: residents.filter((x) => x !== "__all__").join(","),
      invitePermissionsAll: (slot.permissions_mode || "all") !== "scoped",
      inviteDomains: (slot.allowed_domains || []).join(", "),
      inviteEntities: (slot.allowed_entity_ids || [])
        .filter((e) => !this._isDoorEntityId(e))
        .join("\n"),
      inviteAreas: (slot.allowed_area_ids || []).join(","),
      inviteDoors: (slot.allowed_entity_ids || [])
        .filter((e) => this._isDoorEntityId(e))
        .join(","),
      inviteIndefinite: slot.is_indefinite_lifetime !== false,
      inviteLifetimeUnit: slot.lifetime_unit || "days",
      inviteLifetimeValue: String(slot.lifetime_value ?? 7),
      inviteShareLocation: slot.view_others_location_history === true,
      inviteVoice: this._slotHasVoice(slot),
    };
    this._editVoiceOriginal = this._form.inviteVoice;
    this._restoreFormFields();
    this._syncInviteFormUi();
  }

  /** A member's voice permission: off unless an owner gave it (new invites
   *  start off; people who were here before per-person voice kept it). */
  _slotHasVoice(slot) {
    if (typeof slot?.voice_allowed === "boolean") return slot.voice_allowed;
    return slot?.feature_permissions?.voice === true;
  }

  /** Only owners and co-owners may change what a member may do. */
  _viewerIsOwner() {
    return this._dashboard?.viewer_is_owner === true;
  }

  /** `{ feature_permissions: { voice } }` for an invite or Change access, or
   *  nothing when this viewer may not set it, the person runs the home, or a
   *  Change access leaves it as it was. */
  _voicePermissionPayload(isEdit) {
    const f = this._form;
    const kind = f.inviteKind || "guest";
    if (kind === "owner" || kind === "co_owner") return {};
    if (!this._viewerIsOwner()) return {};
    const voice = Boolean(f.inviteVoice);
    if (isEdit && this._editVoiceOriginal === voice) return {};
    return { feature_permissions: { voice } };
  }

  _onInviteSlotChange() {
    this._persistFormState();
    const personId = this._form.inviteSlot;
    if (!personId) return;
    const slot = this._slots.find(
      (s) => String(s.person_entity_id || "") === personId
    );
    if (slot) this._applySlotToInviteForm(slot);
  }

  _syncInviteFormUi() {
    // Options and their selection are set as properties, which no observer sees.
    queueMicrotask(() => this._redrawChipSelects());
    const root = this._root();
    if (!root) return;
    const f = this._form;
    const editing = this._inviteModalMode === "edit";
    const kind = f.inviteKind || "guest";
    const isGuest = kind === "guest";
    const isPrivileged = kind === "owner" || kind === "co_owner";
    const scoped = !f.invitePermissionsAll && !isPrivileged;
    const finite = !f.inviteIndefinite && isGuest;
    const kindSelect = root.getElementById("invite-kind");
    if (kindSelect) kindSelect.disabled = editing;
    root
      .getElementById("invite-kind-locked-hint")
      ?.toggleAttribute("hidden", !editing);
    const uname = root.getElementById("invite-username");
    if (uname) uname.hidden = editing;
    const unameLabel = root.querySelector('label[for="invite-username"]');
    if (unameLabel) unameLabel.hidden = editing;
    const unameHint = uname?.nextElementSibling;
    if (unameHint?.classList?.contains("field-hint")) unameHint.hidden = editing;
    const renameLabel = root.getElementById("invite-rename-linked-label");
    if (renameLabel) {
      const name = String(f.inviteDisplayName || "").trim();
      renameLabel.textContent = name
        ? `Also rename them to “${name}”`
        : "Also rename them to the name above";
    }
    for (const el of root.querySelectorAll(".guest-only")) {
      el.toggleAttribute("hidden", !isGuest);
    }
    for (const el of root.querySelectorAll(".privileged-only")) {
      el.toggleAttribute("hidden", !isPrivileged);
    }
    for (const el of root.querySelectorAll(".not-privileged")) {
      el.toggleAttribute("hidden", isPrivileged);
    }
    // Owners/co-owners always get full device access; hide scoped picker.
    root.getElementById("invite-scoped-fields")?.toggleAttribute("hidden", !scoped);
    // A Home Assistant administrator keeps their groups: only the app limits them.
    const editedAdmin = editing && this._editedRowIsHaAdmin();
    root.getElementById("invite-admin-hint")?.toggleAttribute("hidden", !editedAdmin);
    root.getElementById("invite-limits-enforced")?.toggleAttribute("hidden", editedAdmin);
    const permsAll = root.getElementById("invite-permissions-all");
    if (permsAll) {
      permsAll.disabled = isPrivileged;
      if (isPrivileged && !permsAll.checked) {
        permsAll.checked = true;
        this._form.invitePermissionsAll = true;
      }
    }
    const localOnly = root.getElementById("invite-local-only");
    if (localOnly && isPrivileged) {
      localOnly.checked = false;
      this._form.inviteLocalOnly = false;
    }
    // Changing access leaves the end as it is unless it is set here.
    const setsEnd = !editing || Boolean(f.inviteNewEnd);
    root.getElementById("invite-finite-fields")?.toggleAttribute("hidden", !finite || !setsEnd);
    root.getElementById("invite-indefinite-row")?.toggleAttribute("hidden", !setsEnd);
    root.getElementById("invite-current-end")?.toggleAttribute("hidden", !editing);
    const currentEnd = root.getElementById("invite-current-end-text");
    if (currentEnd) {
      const end = this._editExpiresAt || 0;
      currentEnd.textContent = !end
        ? "No end date."
        : end * 1000 <= Date.now()
          ? `Their access ended ${this._fmtTs(end)}. Set a new end to let them back in.`
          : `Ends ${this._fmtTs(end)}.`;
    }
    // The second sentence is only true of a limited member.
    root.getElementById("invite-voice-limited-hint")?.toggleAttribute("hidden", !scoped);
    const voiceBox = root.getElementById("invite-voice");
    const ownerViewer = this._viewerIsOwner();
    if (voiceBox) voiceBox.disabled = !ownerViewer;
    root.getElementById("invite-voice-owner-only")?.toggleAttribute("hidden", ownerViewer);
    const title = root.getElementById("invite-modal-title");
    const subtitle = root.getElementById("invite-modal-subtitle");
    const primary = root.getElementById("invite-modal-primary");
    if (title) title.textContent = editing ? "Change access" : "Invite someone";
    if (subtitle) {
      subtitle.textContent = editing
        ? "Change what this person can use. To sign in another phone, use Add a phone on their row."
        : "Someone who lives here, a guest, or a co-owner. They join by scanning a QR code with the Finest app.";
    }
    if (primary) {
      primary.textContent = editing
        ? "Save"
        : "Make the invite";
      primary.disabled = this._busy;
    }
    const openInvite = root.getElementById("open-invite-modal");
    const noOwner = this._homeHasNoOwner();
    if (openInvite) {
      openInvite.disabled = this._busy || noOwner;
      openInvite.title = noOwner ? OWNER_REQUIRED_TEXT : "";
    }
    root.getElementById("invite-owner-required")?.toggleAttribute("hidden", !noOwner);
  }

  /** The person being edited is a Home Assistant administrator. */
  _editedRowIsHaAdmin() {
    const pid = this._editPersonId;
    if (!pid) return false;
    const row = (this._dashboard?.invitations || []).find((r) => r.person_entity_id === pid);
    return row?.ha_group === "admin";
  }

  /** True once the people list has loaded and the home has no owner. */
  _homeHasNoOwner() {
    const d = this._dashboard;
    if (!d) return false;
    return !(d.integration?.owner_usernames || []).length;
  }

  _syncOwnerRequiredBanner() {
    const banner = this._root()?.getElementById("owner-required-banner");
    if (banner) banner.hidden = !this._homeHasNoOwner();
  }

  async _ensureInviteFormAux() {
    await this._loadAreas();
    this._fillAreaPicker();
    this._fillDoorPicker();
    this._fillResidentPicker();
    this._syncInviteFormUi();
  }

  _persistFormState() {
    this._form = this._captureFormState();
  }

  _esc(text) {
    return String(text ?? "")
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;")
      .replace(/'/g, "&#39;");
  }

  _fmtTs(ts) {
    if (ts == null || ts === "") return "—";
    const n = Number(ts);
    if (!Number.isFinite(n) || n <= 0) return "—";
    return new Date(n * 1000).toLocaleString();
  }

  _fmtInviteQrLine(qr) {
    if (!qr.configured) return "None";
    const maxUses = qr.max_uses ?? 0;
    const usesLeft = qr.uses_remaining ?? 0;
    const expTs = Number(qr.expires_at);
    const expired =
      qr.is_expired === true ||
      (Number.isFinite(expTs) && expTs > 0 && expTs <= Date.now() / 1000);
    const exhausted = qr.is_exhausted === true || usesLeft <= 0;
    if (expired && usesLeft >= maxUses) {
      return `Expired ${this._fmtTs(qr.expires_at)} · never used`;
    }
    if (expired) {
      return `Expired ${this._fmtTs(qr.expires_at)} · ${usesLeft} of ${maxUses} uses left`;
    }
    if (exhausted) {
      return `Used up · 0 of ${maxUses} uses left`;
    }
    return `Active · ${usesLeft} of ${maxUses} uses left · expires ${this._fmtTs(qr.expires_at)}`;
  }

  _fmtEntity(id) {
    const s = String(id || "").trim();
    if (!s) return "—";
    const dot = s.indexOf(".");
    if (dot >= 0) return s.slice(dot + 1);
    return s;
  }

  _mountShell() {
    const root = this._root();
    root.innerHTML = `
      <style>
        :host {
          display: block;
          width: 100%;
          max-width: none;
          box-sizing: border-box;
          padding: 20px 16px;
          font-family: var(--ha-font-family, sans-serif);
          --finest-content-max: 960px;
          --finest-form-max: 480px;
          /* Design tokens — every component below draws from these so the
             whole panel reads as one surface. Derived from the HA theme
             variables so light and dark themes both hold. */
          --f-accent: var(--primary-color, #3b82f6);
          --f-danger: var(--error-color, #ef5350);
          --f-text: var(--primary-text-color, #e8e8ea);
          --f-muted: var(--secondary-text-color, color-mix(in srgb, var(--primary-text-color, #e8e8ea) 62%, transparent));
          --f-fill: color-mix(in srgb, var(--primary-text-color, #e8e8ea) 6%, transparent);
          --f-fill-hover: color-mix(in srgb, var(--primary-text-color, #e8e8ea) 11%, transparent);
          --f-border: color-mix(in srgb, var(--primary-text-color, #e8e8ea) 14%, transparent);
          --f-border-soft: color-mix(in srgb, var(--primary-text-color, #e8e8ea) 8%, transparent);
          --f-radius: 14px;
          --f-radius-sm: 10px;
        }
        /* The hidden attribute always wins, whatever display a class sets. */
        [hidden] { display: none !important; }
        .panel-head,
        .main-tabs,
        #devices-sub-tabs,
        #error-area,
        #owner-required-banner,
        .main-panel {
          width: 100%;
          max-width: var(--finest-content-max);
          margin-left: auto;
          margin-right: auto;
          box-sizing: border-box;
        }
        .panel-head {
          display: flex;
          align-items: flex-start;
          justify-content: space-between;
          gap: 16px;
          margin: 0 auto 14px;
        }
        /* The Finest logo, then a hairline. panel-logo.png is the brand's
           horizontal artwork (Logos/Horizontalni, "Artboard 12") cropped to
           its own extent at 3x; panel-logo-text.png is its white wordmark
           cut from the same canvas, laid over it in the theme's text colour
           so the wordmark reads on a light Home Assistant too. Hidden on
           narrow screens, like the app's narrow chrome. */
        .panel-head-lead { display: flex; align-items: center; gap: 16px; min-width: 0; }
        .finest-mark {
          position: relative; flex: none;
          height: 48px; width: calc(48px * 1837 / 730);
        }
        /* margin and max-width: the panel's bare img rule (margin 12px 0)
           pushed the artwork a quarter of its height below the wordmark. */
        .finest-mark > * {
          position: absolute; inset: 0; width: 100%; height: 100%;
          margin: 0; max-width: none;
        }
        .finest-mark-text {
          background-color: var(--f-text);
          -webkit-mask: url("/api/finest_app/static/brand/panel-logo-text.png") center / 100% 100% no-repeat;
          mask: url("/api/finest_app/static/brand/panel-logo-text.png") center / 100% 100% no-repeat;
        }
        .finest-mark-rule { flex: none; align-self: stretch; width: 1px; background: var(--f-border-soft); }
        @media (max-width: 600px) {
          .finest-mark, .finest-mark-rule { display: none; }
        }
        h1 { margin: 0; font-size: 1.45rem; font-weight: 700; letter-spacing: -0.01em; }
        .home-head { min-width: 0; display: grid; gap: 6px; }
        .home-head-title { display: flex; align-items: center; gap: 10px; flex-wrap: wrap; }
        .home-chip {
          font-size: 0.78rem; font-weight: 600; padding: 3px 10px; border-radius: 999px;
          background: var(--f-fill); color: var(--f-muted); border: 1px solid var(--f-border-soft);
        }
        .home-chip-installation {
          color: var(--f-accent);
          background: color-mix(in srgb, var(--f-accent) 12%, transparent);
          border-color: color-mix(in srgb, var(--f-accent) 30%, transparent);
        }
        .home-head-meta, .home-head-services {
          display: flex; flex-wrap: wrap; align-items: center; gap: 4px 16px;
          font-size: 0.88rem; color: var(--f-text);
        }
        .home-head-services { gap: 6px; }
        .svc-group { display: inline-flex; flex-wrap: wrap; align-items: center; gap: 6px; margin-right: 10px; }
        .meta-label {
          color: var(--f-muted); margin-right: 6px; font-size: 0.78rem;
          text-transform: uppercase; letter-spacing: 0.04em;
        }
        .meta-warn { color: var(--warning-color, #e6a23c); }
        /* No owner yet: nothing that brings people in works, on any tab. */
        .owner-banner {
          display: flex; flex-wrap: wrap; align-items: center; gap: 8px 14px;
          padding: 10px 14px; margin: 0 auto 14px; border-radius: var(--f-radius-sm);
          border: 1px solid color-mix(in srgb, var(--warning-color, #e6a23c) 45%, transparent);
          background: color-mix(in srgb, var(--warning-color, #e6a23c) 12%, transparent);
          color: var(--f-text); font-size: 0.92rem;
        }
        .owner-banner strong { color: var(--warning-color, #e6a23c); }
        /* Home Assistant restarting or out of reach: one card says so, stays
           in view while scrolling, and the rest waits greyed out until the
           page reloads or loads its data again (_syncRestartBanner). */
        .restart-banner {
          position: sticky; top: 12px; z-index: 70;
          width: 100%; max-width: var(--finest-content-max); box-sizing: border-box;
          display: flex; align-items: center; gap: 14px;
          padding: 14px 16px; margin: 0 auto 14px; border-radius: var(--f-radius);
          border: 1px solid color-mix(in srgb, var(--f-accent) 45%, transparent);
          background: color-mix(in srgb, var(--f-accent) 14%, var(--card-background-color, #1c1c1e));
          color: var(--f-text); box-shadow: 0 6px 24px rgba(0, 0, 0, 0.18);
        }
        .restart-banner-text { flex: 1; min-width: 0; display: grid; gap: 4px; }
        .restart-banner-title { font-weight: 600; font-size: 1rem; }
        .restart-banner-note { color: var(--f-muted); font-size: 0.9rem; }
        .restart-spinner {
          flex: none; width: 22px; height: 22px; border-radius: 50%;
          border: 3px solid color-mix(in srgb, var(--f-accent) 25%, transparent);
          border-top-color: var(--f-accent);
          animation: restart-spin 0.9s linear infinite;
        }
        @keyframes restart-spin { to { transform: rotate(360deg); } }
        @media (prefers-reduced-motion: reduce) { .restart-spinner { animation-duration: 3s; } }
        :host([data-restarting]) .panel-head,
        :host([data-restarting]) .main-tabs,
        :host([data-restarting]) #devices-sub-tabs,
        :host([data-restarting]) #error-area,
        :host([data-restarting]) #owner-required-banner,
        :host([data-restarting]) .main-panel {
          opacity: 0.45; pointer-events: none; user-select: none;
        }
        .svc {
          font-size: 0.8rem; padding: 2px 9px; border-radius: 999px;
          border: 1px solid var(--f-border-soft); color: var(--f-muted);
        }
        .svc-on {
          color: var(--success-color, #43a047);
          border-color: color-mix(in srgb, var(--success-color, #43a047) 40%, transparent);
          background: color-mix(in srgb, var(--success-color, #43a047) 10%, transparent);
        }
        .panel-search {
          position: relative;
          flex: 0 1 340px;
          min-width: 180px;
        }
        .panel-search input {
          width: 100%;
          max-width: none;
          border-radius: 999px;
          padding: 8px 16px;
        }
        .panel-search-results {
          position: absolute;
          top: calc(100% + 6px);
          left: 0;
          right: 0;
          z-index: 60;
          background: var(--card-background-color, #1c1c1e);
          border: 1px solid var(--f-border);
          border-radius: var(--f-radius-sm);
          box-shadow: 0 10px 30px rgba(0, 0, 0, 0.35);
          max-height: 340px;
          overflow: auto;
        }
        .panel-search-results[hidden] { display: none !important; }
        .panel-search-result {
          display: block;
          width: 100%;
          text-align: left;
          border: none;
          border-radius: 0;
          background: transparent;
          padding: 9px 14px;
          cursor: pointer;
        }
        .panel-search-result:hover { background: var(--f-fill-hover); }
        .panel-search-result .psr-tab {
          display: block;
          font-size: 10.5px;
          font-weight: 600;
          text-transform: uppercase;
          letter-spacing: 0.05em;
          color: var(--f-muted);
          margin-bottom: 1px;
        }
        .panel-search-result .psr-label {
          font-size: 0.92rem;
          color: var(--f-text);
        }
        .panel-search-empty {
          padding: 10px 14px;
          color: var(--f-muted);
          font-size: 0.9rem;
        }
        .search-hit {
          outline: 2px solid var(--f-accent);
          outline-offset: 3px;
          border-radius: 6px;
        }
        h2 { margin: 26px 0 6px; font-size: 1.05rem; font-weight: 600; }
        h3 { margin: 14px 0 6px; font-size: 0.95rem; opacity: 0.85; }
        /* Shared action chrome — native UA button styles mismatch in shadow DOM. */
        button {
          appearance: none;
          -webkit-appearance: none;
          box-sizing: border-box;
          margin: 0;
          font: inherit;
          font-size: 0.9rem;
          font-weight: 500;
          line-height: 1.25;
          padding: 7px 14px;
          border-radius: var(--f-radius-sm);
          border: 1px solid var(--f-border);
          background: var(--f-fill);
          color: var(--f-text);
          cursor: pointer;
          transition: background 0.15s ease, border-color 0.15s ease;
        }
        button:hover:not(:disabled) { background: var(--f-fill-hover); }
        button:focus-visible {
          outline: 2px solid color-mix(in srgb, var(--f-accent) 60%, transparent);
          outline-offset: 1px;
        }
        button:disabled {
          opacity: 0.5;
          cursor: default;
        }
        button.primary {
          background: var(--f-accent);
          color: #fff;
          border-color: transparent;
          font-weight: 600;
        }
        button.primary:hover:not(:disabled) {
          background: color-mix(in srgb, var(--f-accent) 86%, #000 14%);
        }
        button.link-like {
          background: none;
          border: none;
          padding: 0;
          color: var(--f-accent);
          font: inherit;
          cursor: pointer;
          text-align: left;
        }
        button.danger:not(.primary) {
          color: var(--f-danger);
          border-color: color-mix(in srgb, var(--f-danger) 35%, transparent);
          background: color-mix(in srgb, var(--f-danger) 7%, transparent);
        }
        button.danger:not(.primary):hover:not(:disabled) {
          background: color-mix(in srgb, var(--f-danger) 14%, transparent);
        }
        button.primary.danger {
          background: #c62828;
          color: #fff;
          border-color: transparent;
        }
        .sub-tabs {
          display: flex; flex-wrap: wrap; gap: 3px;
          margin-bottom: 20px; padding: 4px;
          width: fit-content; max-width: 100%;
          border-radius: 20px;
          background: var(--f-fill);
        }
        /* One row of tabs, underlined; scrolls sideways on a phone instead
           of wrapping into a second row. */
        .main-tabs {
          display: flex; gap: 2px;
          margin-bottom: 20px;
          border-bottom: 1px solid var(--f-border);
          overflow-x: auto; scrollbar-width: none;
        }
        .main-tabs::-webkit-scrollbar { display: none; }
        .main-tabs button {
          padding: 10px 14px;
          font-size: 0.95rem;
          background: transparent;
          border: none;
          border-bottom: 2px solid transparent;
          border-radius: 0;
          margin-bottom: -1px;
          white-space: nowrap;
          color: var(--f-muted);
        }
        .main-tabs button:hover:not(.active):not(:disabled) {
          background: transparent;
          color: var(--f-text);
        }
        .main-tabs button.active {
          font-weight: 600; color: var(--f-text); border-bottom-color: var(--f-accent);
        }
        .sub-tabs button {
          padding: 7px 14px;
          font-size: 0.9rem;
          background: transparent;
          border: none;
          border-radius: 999px;
          white-space: nowrap;
          color: var(--f-muted);
        }
        .sub-tabs button:hover:not(.active):not(:disabled) {
          background: var(--f-fill-hover);
          color: var(--f-text);
        }
        .sub-tabs button.active {
          font-weight: 600; background: var(--f-accent); color: #fff;
        }
        #devices-sub-tabs { background: none; padding: 0; margin-top: -8px; }
        h4 { margin: 0 0 4px; font-size: 0.9rem; font-weight: 600; }
        .role-columns { display: grid; grid-template-columns: repeat(auto-fit, minmax(220px, 1fr)); gap: 8px 24px; }
        .role-columns .owner-role-section { margin: 0; }
        .field-row { display: flex; flex-wrap: wrap; gap: 0 12px; }
        .field-row > div { min-width: 120px; }
        .field-row > .grow { flex: 1 1 180px; }
        .sticky-save {
          position: sticky; bottom: 0; z-index: 5;
          padding: 10px 0; margin-top: 8px;
          background: var(--primary-background-color, #111);
        }
        /* These are not the bordered boxes the global details rule draws. */
        details.fold, details.person, details.more-menu {
          max-width: none; margin: 0; padding: 0; border: none; border-radius: 0; background: none;
        }
        details.person > summary::before, details.more-menu > summary::before { display: none; }
        details.fold {
          margin-top: 12px; border-top: 1px solid var(--f-border-soft); padding-top: 4px;
        }
        details.fold > summary { color: var(--f-muted); font-weight: 500; font-size: 0.9rem; padding: 6px 0; }
        .access-summary { display: flex; gap: 8px; align-items: baseline; flex-wrap: wrap; margin: 4px 0 10px; }
        .access-summary a { overflow-wrap: anywhere; }
        ol.steps { list-style: none; margin: 8px 0 12px; padding: 0; display: grid; gap: 8px; }
        ol.steps[hidden] { display: none; }
        ol.steps li { display: flex; gap: 10px; align-items: flex-start; }
        ol.steps .step-mark {
          flex: 0 0 22px; height: 22px; border-radius: 50%; display: inline-flex;
          align-items: center; justify-content: center; font-size: 0.8rem;
          border: 1.5px solid var(--f-border); color: #fff;
        }
        ol.steps li.step-done .step-mark { background: var(--success-color, #43a047); border-color: transparent; }
        ol.steps .field-hint { margin: 0; }
        .choice-list { display: grid; gap: 8px; margin: 12px 0; }
        .choice {
          display: flex; gap: 12px; align-items: flex-start; cursor: pointer;
          padding: 12px 14px; border-radius: var(--f-radius-sm);
          border: 1px solid var(--f-border-soft); background: var(--f-fill);
        }
        .choice:hover { border-color: var(--f-border); }
        .choice-on { border-color: var(--f-accent); background: color-mix(in srgb, var(--f-accent) 9%, transparent); }
        .choice-disabled { cursor: default; opacity: 0.6; }
        .choice input { margin-top: 3px; }
        .choice-body { display: grid; gap: 2px; }
        .choice-title { font-weight: 600; }
        .choice-text { color: var(--f-muted); font-size: 0.88rem; }
        .choice-text.choice-reason { font-weight: 600; }
        .relay-own { padding: 4px 0 4px 2px; }
        #installer-panel.own-home > :not(#own-home-installer-code) { display: none; }
        .status-line { margin: 8px 0; display: flex; gap: 8px; align-items: baseline; flex-wrap: wrap; }
        a.learn-more { color: var(--f-accent); white-space: nowrap; text-decoration: none; }
        a.learn-more:hover { text-decoration: underline; }
        a.learn-more::after { content: " ↗"; font-size: 0.8em; }
        h3 .h-link { font-weight: 400; font-size: 0.85rem; margin-left: 6px; }
        .chip-picker { display: flex; flex-wrap: wrap; gap: 6px; margin: 4px 0 8px; }
        .chip-picker .chip {
          padding: 6px 12px; border-radius: 999px; font-size: 0.88rem; font-weight: 500;
          background: var(--f-fill); border: 1px solid var(--f-border-soft); color: var(--f-text);
        }
        .chip-picker .chip.chip-on {
          background: color-mix(in srgb, var(--f-accent) 16%, transparent);
          border-color: var(--f-accent); color: var(--f-text);
        }
        .chip-picker .chip.chip-on::before { content: "✓ "; color: var(--f-accent); }
        .people-group h2 { display: flex; align-items: baseline; gap: 8px; margin: 22px 0 8px; }
        .people-group h2 .count { color: var(--f-muted); font-weight: 500; font-size: 0.85rem; }
        .people-group > .field-hint { margin: -4px 0 8px; }
        /* No overflow: hidden here: it cut off a person's More menu, which
           opens below the card. The rows round their own corners instead. */
        .people-list {
          border: 1px solid var(--f-border-soft); border-radius: var(--f-radius);
          background: var(--card-background-color, transparent);
        }
        .people-list > details.person:first-child > summary {
          border-top-left-radius: var(--f-radius); border-top-right-radius: var(--f-radius);
        }
        .people-list > details.person:last-child:not([open]) > summary {
          border-bottom-left-radius: var(--f-radius); border-bottom-right-radius: var(--f-radius);
        }
        details.person + details.person { border-top: 1px solid var(--f-border-soft); }
        details.person > summary {
          display: flex; align-items: center; gap: 12px; padding: 10px 14px;
          cursor: pointer; list-style: none; font-weight: 400; font-size: 1rem;
        }
        details.person > summary::-webkit-details-marker { display: none; }
        details.person > summary:hover { background: var(--f-fill); }
        details.person[open] > summary { background: var(--f-fill); }
        .avatar {
          flex: 0 0 34px; height: 34px; border-radius: 50%; display: inline-flex;
          align-items: center; justify-content: center; font-weight: 700;
          background: color-mix(in srgb, var(--f-accent) 18%, transparent); color: var(--f-accent);
        }
        .person-main { display: grid; min-width: 0; flex: 1 1 auto; }
        .person-name { font-weight: 600; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
        .person-sub { color: var(--f-muted); font-size: 0.85rem; }
        .person-tags { display: flex; flex-wrap: wrap; gap: 4px; justify-content: flex-end; }
        .person-body { padding: 4px 14px 14px 60px; display: grid; gap: 12px; }
        dl.facts {
          display: grid; grid-template-columns: repeat(auto-fit, minmax(200px, 1fr));
          gap: 8px 20px; margin: 0;
        }
        dl.facts dt { color: var(--f-muted); font-size: 0.78rem; }
        dl.facts dd { margin: 0; overflow-wrap: anywhere; }
        .person-devices ul { list-style: none; margin: 0; padding: 0; display: grid; gap: 4px; }
        .person-devices li { display: flex; justify-content: space-between; gap: 12px; align-items: baseline; }
        .person-devices .muted { color: var(--f-muted); font-size: 0.85rem; }
        button.link-like.danger-link { color: var(--f-danger); font-size: 0.85rem; }
        .person-actions { display: flex; flex-wrap: wrap; gap: 8px; align-items: flex-start; }
        details.more-menu { position: relative; }
        details.more-menu > summary {
          list-style: none; cursor: pointer; padding: 7px 14px; border-radius: var(--f-radius-sm);
          font-weight: 500; display: block;
          border: 1px solid var(--f-border); background: var(--f-fill); font-size: 0.9rem;
        }
        details.more-menu > summary::-webkit-details-marker { display: none; }
        details.more-menu > summary::after { content: " ▾"; color: var(--f-muted); }
        .more-items {
          position: absolute; z-index: 20; top: calc(100% + 4px); left: 0; min-width: 220px;
          display: grid; padding: 6px; gap: 2px; border-radius: var(--f-radius-sm);
          background: var(--card-background-color, #1c1c1e); border: 1px solid var(--f-border);
          box-shadow: 0 10px 30px rgba(0, 0, 0, 0.3);
        }
        .more-items button { text-align: left; border: none; background: transparent; }
        .more-items button:hover:not(:disabled) { background: var(--f-fill-hover); }
        @media (max-width: 600px) {
          .person-body { padding-left: 14px; }
          .person-tags { display: none; }
          details.person[open] .person-tags { display: flex; }
        }
        .main-panel[hidden], .backup-modal-backdrop[hidden],
        .invite-modal-backdrop[hidden] { display: none !important; }
        .status-chips { display: flex; flex-wrap: wrap; gap: 6px; margin: 12px 0 16px; }
        .status-chips button {
          padding: 6px 12px;
          border-radius: 999px;
          background: var(--f-fill);
          border: 1px solid transparent;
          color: var(--f-muted);
        }
        .status-chips button.active {
          background: var(--f-accent);
          color: #fff;
          border-color: transparent;
          font-weight: 600;
        }
        /* The invite QR: its own popup, centred, closed with Close, a click
           outside or Escape. */
        .invite-modal-backdrop.invite-qr-backdrop { align-items: center; }
        .invite-qr-modal { width: min(440px, 100%); }
        .invite-qr-modal img { display: block; margin: 0 auto 12px; max-width: 100%; }
        .invite-modal-backdrop {
          position: fixed;
          inset: 0;
          z-index: 1000;
          background: rgba(0, 0, 0, 0.45);
          display: flex;
          align-items: flex-start;
          justify-content: center;
          padding: 32px 16px;
          overflow: auto;
        }
        .invite-modal {
          width: min(640px, 100%);
          background: var(--card-background-color, #fff);
          border-radius: 12px;
          padding: 18px 18px 20px;
          box-shadow: 0 8px 32px rgba(0, 0, 0, 0.25);
        }
        .invite-modal-head {
          display: flex;
          justify-content: space-between;
          align-items: flex-start;
          gap: 12px;
          margin-bottom: 12px;
        }
        .invite-modal-actions {
          display: flex;
          flex-wrap: wrap;
          gap: 8px;
          margin-top: 16px;
        }
        .card .actions {
          display: flex;
          flex-wrap: wrap;
          gap: 8px;
          margin-top: 12px;
        }
        .toolbar { display: flex; flex-wrap: wrap; gap: 8px; align-items: center; margin: 16px 0 12px; }
        .cards { display: grid; gap: 12px; }
        .card {
          padding: 14px 16px; border-radius: 12px;
          border: 1px solid var(--divider-color, #ddd);
          background: var(--card-background-color, #fff);
          box-shadow: 0 1px 2px rgba(0,0,0,0.06);
        }
        .card-head { display: flex; flex-wrap: wrap; justify-content: space-between; gap: 8px; margin-bottom: 10px; }
        .card-title { font-size: 1.05rem; font-weight: 700; }
        .card-sub { opacity: 0.72; font-size: 0.88rem; }
        .badges { display: flex; flex-wrap: wrap; gap: 6px; margin: 8px 0; }
        .badge {
          font-size: 0.75rem; padding: 3px 8px; border-radius: 999px;
          background: var(--secondary-background-color, #eee);
        }
        .badge.on { background: #e8f5e9; color: #1b5e20; }
        .badge.off { background: #fce4ec; color: #880e4f; }
        .badge.warn { background: #fff3e0; color: #e65100; }
        .badge.fail { background: #ffebee; color: #b71c1c; }
        .badge.status-active { background: #e3f2fd; color: #0d47a1; }
        .badge.status-paused { background: #fff3e0; color: #e65100; }
        .badge.status-expired { background: #f3e5f5; color: #4a148c; }
        .badge.status-revoked { background: #ffebee; color: #b71c1c; }
        .kv { display: grid; grid-template-columns: minmax(120px, 38%) 1fr; gap: 4px 10px; font-size: 0.88rem; margin: 8px 0; }
        .kv dt { opacity: 0.7; margin: 0; }
        .kv dd { margin: 0; word-break: break-word; }
        .actions { display: flex; flex-wrap: wrap; gap: 8px; margin-top: 10px; }
        .actions button {
          padding: 6px 10px;
          font-size: 0.82rem;
        }
        .device-row {
          display: flex;
          flex-wrap: wrap;
          align-items: center;
          justify-content: space-between;
          gap: 8px;
          margin: 4px 0;
        }
        .device-row button {
          padding: 4px 8px;
          font-size: 0.78rem;
        }
        .empty {
          color: var(--f-muted);
          font-style: italic;
          font-size: 0.9rem;
          padding: 14px;
          border: 1px dashed var(--f-border);
          border-radius: var(--f-radius-sm);
          margin: 10px 0;
        }
        .push-quota-section { margin-bottom: 18px; }
        .push-quota-device {
          padding: 12px 14px; border-radius: 10px; margin-top: 10px;
          border: 1px solid var(--divider-color, #ddd);
          background: var(--secondary-background-color, #fafafa);
        }
        .push-quota-head {
          display: flex; flex-wrap: wrap; justify-content: space-between; gap: 8px;
          margin-bottom: 8px; font-size: 0.92rem;
        }
        .push-quota-meta { opacity: 0.75; font-size: 0.82rem; }
        .push-quota-bar-wrap {
          height: 8px; border-radius: 999px; overflow: hidden;
          background: var(--divider-color, #ddd); margin: 6px 0 10px;
        }
        .push-quota-bar {
          height: 100%; border-radius: 999px;
          background: var(--primary-color, #03a9f4);
        }
        .push-quota-bar.warn { background: #fb8c00; }
        .push-quota-bar.danger { background: #e53935; }
        .push-quota-chart {
          display: grid; grid-template-columns: repeat(30, minmax(0, 1fr)); gap: 2px;
          align-items: end; height: 56px; margin-top: 6px;
        }
        .push-quota-chart-col {
          display: flex; flex-direction: column; align-items: center; gap: 2px; min-width: 0;
        }
        .push-quota-chart-bar {
          width: 100%; min-height: 1px; border-radius: 2px 2px 0 0;
          background: var(--primary-color, #03a9f4); opacity: 0.85;
        }
        .push-quota-chart-bar.zero { opacity: 0.15; background: var(--divider-color, #bbb); }
        .push-quota-chart-label {
          font-size: 0.55rem; opacity: 0.55; writing-mode: vertical-rl;
          transform: rotate(180deg); max-height: 28px; overflow: hidden;
        }
        .mute-section { margin-bottom: 18px; }
        .mute-block {
          padding: 12px 14px; border-radius: 10px; margin-top: 10px;
          border: 1px solid var(--divider-color, #ddd);
          background: var(--secondary-background-color, #fafafa);
        }
        .mute-block-title { font-weight: 600; font-size: 0.95rem; }
        .mute-block-sub { opacity: 0.72; font-size: 0.82rem; margin-top: 2px; }
        .mute-list { margin: 8px 0 0; padding-left: 18px; }
        .mute-list li { margin: 4px 0; word-break: break-word; }
        .mute-entity-id { opacity: 0.65; font-size: 0.78rem; }
        img { max-width: 280px; display: block; margin: 12px 0; }
        .error { color: var(--error-color, #b00020); margin: 8px 0; }
        .warn { color: var(--warning-color, #c60); }
        .invite-qr-fields {
          display: flex;
          flex-direction: column;
          gap: 12px;
          margin: 12px 0 4px;
          max-width: min(560px, var(--finest-content-max));
        }
        .invite-qr-field > .invite-field-label {
          display: block;
          margin: 0 0 6px;
          font-size: 0.85rem;
          opacity: 0.75;
        }
        .invite-qr-field .input-with-action {
          max-width: none;
        }
        .invite-qr-field input[readonly] {
          opacity: 1;
          font-variant-numeric: tabular-nums;
        }
        .invite-qr-field.invite-link-field input[readonly] {
          font-family: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace;
          font-size: 0.82rem;
          text-overflow: ellipsis;
          overflow: hidden;
          white-space: nowrap;
        }
        .invite-qr-meta.kv {
          margin: 4px 0 0;
          max-width: min(560px, var(--finest-content-max));
        }
        .hint { opacity: 0.8; font-size: 0.9em; }
        label { display: block; margin: 16px 0 6px; }
        .main-panel > label:first-of-type,
        .form-section > label:first-of-type {
          margin-top: 4px;
        }
        input, select, textarea {
          width: 100%;
          max-width: var(--finest-form-max);
          padding: 8px 12px;
          box-sizing: border-box;
          font: inherit;
          line-height: 1.35;
          border-radius: var(--f-radius-sm);
          border: 1px solid var(--f-border);
          background: color-mix(in srgb, var(--primary-text-color, #e8e8ea) 4%, transparent);
          color: var(--f-text);
          transition: border-color 0.15s ease;
        }
        input:focus-visible, select:focus-visible, textarea:focus-visible {
          outline: none;
          border-color: color-mix(in srgb, var(--f-accent) 65%, transparent);
        }
        input[type="checkbox"], input[type="radio"] {
          accent-color: var(--f-accent);
          width: 16px;
          height: 16px;
        }
        code {
          font-family: var(--code-font-family, ui-monospace, SFMono-Regular, Menlo, monospace);
          font-size: 0.8em;
          padding: 2px 7px;
          border-radius: 6px;
          background: var(--f-fill);
          color: var(--f-muted);
          word-break: break-all;
        }
        details {
          margin: 12px 0;
          border: 1px solid var(--f-border-soft);
          border-radius: var(--f-radius-sm);
          padding: 0 14px;
          background: color-mix(in srgb, var(--primary-text-color, #e8e8ea) 2.5%, transparent);
          max-width: min(560px, var(--finest-content-max));
        }
        summary {
          cursor: pointer;
          padding: 11px 0;
          font-weight: 600;
          font-size: 0.92rem;
          list-style: none;
          display: flex;
          align-items: center;
          gap: 8px;
          user-select: none;
        }
        summary::-webkit-details-marker { display: none; }
        summary::before {
          content: "";
          width: 0; height: 0;
          border-left: 5px solid var(--f-muted);
          border-top: 4px solid transparent;
          border-bottom: 4px solid transparent;
          transition: transform 0.15s ease;
          flex: 0 0 auto;
        }
        details[open] > summary::before { transform: rotate(90deg); }
        details[open] > summary {
          border-bottom: 1px solid var(--f-border-soft);
          margin-bottom: 12px;
        }
        input[type="number"] { max-width: 140px; }
        /* Mask paste secret without type=password (PMs autofill those). */
        input.secret-paste {
          -webkit-text-security: disc;
        }
        textarea {
          max-width: min(560px, var(--finest-content-max));
          min-height: 88px;
          resize: vertical;
        }
        .field-hint {
          opacity: 0.75;
          font-size: 0.85em;
          line-height: 1.45;
          margin: 6px 0 16px;
          max-width: min(560px, var(--finest-content-max));
        }
        .access-url-list {
          display: flex;
          flex-direction: column;
          gap: 6px;
          margin: 6px 0 16px;
          max-width: min(560px, var(--finest-content-max));
        }
        .access-url-list a {
          word-break: break-all;
        }
        .access-url-list .access-url-label {
          opacity: 0.75;
          font-size: 0.85em;
          margin-right: 6px;
        }
        .status-card {
          display: flex;
          flex-direction: column;
          gap: 8px;
          margin: 10px 0 16px;
          padding: 12px 14px;
          border-radius: 10px;
          border: 1px solid var(--divider-color, #8884);
          background: var(--secondary-background-color, #2a2a2a);
          max-width: min(560px, var(--finest-content-max));
        }
        .status-card[hidden] {
          display: none !important;
        }
        .status-card-head {
          display: flex;
          flex-wrap: wrap;
          align-items: center;
          gap: 8px 10px;
        }
        .status-card-title {
          font-weight: 600;
          font-size: 0.95rem;
        }
        .status-card-meta {
          font-size: 0.82rem;
          opacity: 0.75;
          overflow-wrap: anywhere;
        }
        .status-card-note {
          font-size: 0.85rem;
          opacity: 0.85;
          line-height: 1.4;
          margin: 0;
        }
        .status-card.tone-ok {
          border-color: color-mix(in srgb, #2e7d32 45%, var(--divider-color, #888));
        }
        .status-card.tone-warn {
          border-color: color-mix(in srgb, #ef6c00 45%, var(--divider-color, #888));
        }
        .status-card.tone-fail {
          border-color: color-mix(in srgb, #c62828 50%, var(--divider-color, #888));
        }
        .status-card-sites {
          margin: 0;
          padding-left: 18px;
          font-size: 0.85rem;
          opacity: 0.85;
          line-height: 1.5;
        }
        #finest-remote .checkbox-row input:disabled,
        #finest-remote .checkbox-row input:disabled + label { cursor: not-allowed; }
        #finest-remote .checkbox-row input:disabled + label { opacity: 0.5; }
        .finest-remote-error { color: var(--error-color, #c62828); font-size: 0.88rem; }
        .finest-remote-address { display: inline-block; max-width: 100%; overflow-wrap: anywhere; }
        #finest-remote-port .finest-remote-port-row { max-width: 320px; margin-top: 4px; }
        #finest-remote-modes-note { margin: 6px 0 0; }
        .finest-remote-forward { font-weight: 600; }
        .input-with-action {
          display: flex;
          gap: 8px;
          align-items: stretch;
          max-width: var(--finest-form-max);
        }
        .input-with-action > input {
          flex: 1 1 auto;
          width: auto;
          min-width: 0;
          max-width: none;
        }
        .input-with-action > button {
          flex: 0 0 auto;
          white-space: nowrap;
        }
        input[readonly] {
          opacity: 0.72;
          cursor: default;
        }
        .main-panel > .field-hint:first-child {
          margin-top: 0;
          margin-bottom: 18px;
        }
        .checkbox-row + .field-hint {
          margin-top: 2px;
        }
        .required-mark {
          color: var(--error-color, #c62828);
        }
        .settings-note {
          padding: 10px 12px; border-radius: 8px; margin: 12px 0 16px;
          background: var(--secondary-background-color, #f4f4f4);
          font-size: 0.9em;
          max-width: var(--finest-form-max);
        }
        .settings-note.ok {
          background: #e8f5e9;
          color: #1b5e20;
        }
        .settings-note.warn {
          color: var(--warning-color, #c60);
        }
        .settings-note.fail {
          background: #ffebee;
          color: #b71c1c;
        }
        #slot-loading { opacity: 0.7; font-size: 0.9em; }
        .form-section {
          margin: 18px 0; padding: 18px; border-radius: var(--f-radius);
          border: 1px solid var(--f-border-soft);
          background: color-mix(in srgb, var(--primary-text-color, #e8e8ea) 3%, transparent);
        }
        .form-section h3 { margin: 0 0 14px; font-size: 1rem; font-weight: 600; }
        .checkbox-row {
          display: flex; align-items: center; gap: 10px;
          margin: 6px 0; padding: 5px 0;
        }
        .checkbox-row input[type="checkbox"],
        .checkbox-row input[type="radio"] { width: 16px; max-width: none; flex: 0 0 auto; margin: 0; }
        .checkbox-row label { margin: 0; flex: 1 1 auto; line-height: 1.4; cursor: pointer; }
        #webrtc-enabled-fields.disabled-fieldset { opacity: 0.5; pointer-events: none; }
        #webrtc-config-root.disabled-fieldset { opacity: 0.55; pointer-events: none; }
        .owner-role-section {
          margin: 28px 0 14px;
        }
        .owner-role-section h3 {
          margin: 0 0 8px;
          font-size: 15px;
          font-weight: 600;
        }
        .role-checkbox-list {
          display: grid;
          gap: 0;
          margin-top: 10px;
          border: 1px solid var(--f-border-soft);
          border-radius: var(--f-radius-sm);
          overflow: hidden;
          max-width: min(560px, var(--finest-content-max));
        }
        .role-checkbox-row {
          margin: 0;
          padding: 9px 12px;
          border-top: 1px solid var(--f-border-soft);
        }
        .role-checkbox-row:first-child { border-top: none; }
        .role-checkbox-row:hover {
          background: color-mix(in srgb, var(--primary-text-color, #e8e8ea) 3%, transparent);
        }
        .role-checkbox-row .role-username {
          color: var(--f-muted);
          font-size: 12px;
        }
        .role-checkbox-row input[disabled] {
          opacity: 0.85;
          cursor: default;
        }
        .backup-section {
          margin-top: 0;
        }
        .backup-table {
          width: 100%;
          border-collapse: collapse;
          font-size: 0.88rem;
          margin-top: 10px;
        }
        .backup-table th,
        .backup-table td {
          text-align: left;
          padding: 10px 10px;
          border-bottom: 1px solid var(--f-border-soft);
          vertical-align: middle;
        }
        .backup-table th {
          color: var(--f-muted);
          font-weight: 600;
          font-size: 0.72rem;
          text-transform: uppercase;
          letter-spacing: 0.05em;
          padding-top: 4px;
          padding-bottom: 8px;
        }
        .backup-table tbody tr:last-child td { border-bottom: none; }
        .backup-table tbody tr:hover td { background: color-mix(in srgb, var(--primary-text-color, #e8e8ea) 2.5%, transparent); }
        .backup-table td:first-child { font-weight: 500; }
        .backup-table .row-actions { justify-content: flex-end; }
        .backup-table th:last-child { text-align: right; }
        .backup-table .row-actions button { padding: 5px 11px; font-size: 0.82rem; }
        .row-actions {
          display: flex;
          flex-wrap: wrap;
          gap: 6px;
          align-items: center;
        }
        .sysauto-card {
          margin: 16px 0;
          padding: 16px 18px;
          border: 1px solid var(--f-border-soft);
          border-radius: var(--f-radius);
          background: color-mix(in srgb, var(--primary-text-color, #e8e8ea) 3%, transparent);
        }
        .sysauto-card-head {
          display: flex;
          align-items: flex-start;
          justify-content: space-between;
          gap: 12px;
        }
        .sysauto-card-title {
          font-size: 1.02rem;
          font-weight: 600;
          margin: 0;
        }
        .sysauto-card-blurb {
          color: var(--f-muted);
          font-size: 0.85rem;
          line-height: 1.45;
          margin: 4px 0 0;
          max-width: 60ch;
        }
        .sysauto-card-head > button { flex: 0 0 auto; }
        .sysauto-card > #appliance-editor { margin-top: 12px; }
        .sysauto-editor-row > td { padding: 12px 0 16px; }
        .sysauto-card .backup-table { margin-top: 12px; }
        .sysauto-card .empty { margin: 12px 0 0; }
        .sysauto-diag {
          margin-top: 14px;
          padding: 12px;
          border: 1px solid var(--f-border-soft);
          border-radius: var(--f-radius-sm);
        }
        .sysauto-diag h3 {
          margin: 0 0 8px;
          font-size: 0.95rem;
        }
        .sysauto-diag .status-card { margin-bottom: 8px; }
        .backup-row-actions {
          display: flex;
          flex-wrap: wrap;
          gap: 6px;
          align-items: center;
        }
        .backup-row-actions select {
          appearance: none;
          -webkit-appearance: none;
          box-sizing: border-box;
          max-width: 220px;
          width: auto;
          min-width: 160px;
          margin: 0;
          padding: 7px 28px 7px 12px;
          border-radius: 8px;
          border: 1px solid var(--divider-color, #888);
          background-color: var(--secondary-background-color, #2a2a2a);
          background-image: linear-gradient(45deg, transparent 50%, currentColor 50%),
            linear-gradient(135deg, currentColor 50%, transparent 50%);
          background-position: calc(100% - 14px) calc(50% + 1px), calc(100% - 9px) calc(50% + 1px);
          background-size: 5px 5px, 5px 5px;
          background-repeat: no-repeat;
          color: var(--primary-text-color, inherit);
          font: inherit;
          line-height: 1.25;
          cursor: pointer;
        }
        .backup-row-actions button {
          padding: 7px 14px;
          font-size: inherit;
        }
        .packages-line-text {
          background: var(--secondary-background-color, #f4f4f4);
          border-radius: 8px;
          padding: 10px 12px;
          white-space: pre-wrap;
          word-break: break-all;
          font-size: 0.85rem;
        }
        .ha-notices { display: grid; gap: 8px; margin-bottom: 12px; }
        .ha-notice {
          border: 1px solid var(--warning-color, #c77700);
          border-radius: 10px;
          padding: 10px 12px;
          background: var(--card-background-color, #fff);
        }
        .ha-notice-title { font-weight: 600; }
        .ha-notice ul, .ha-change-section ul { margin: 6px 0 0; padding-left: 18px; }
        .ha-notice .toolbar { margin-top: 8px; }
        .ha-change-section { margin: 12px 0; }
        .ha-change-section h4 { margin: 0 0 4px; }
        .ha-change-section li { margin: 4px 0; overflow-wrap: anywhere; }
        .ha-change-detail { color: var(--f-muted, #666); font-size: 0.85rem; }
        .backup-modal-backdrop {
          position: fixed;
          inset: 0;
          background: rgba(0, 0, 0, 0.45);
          display: flex;
          align-items: center;
          justify-content: center;
          z-index: 1000;
          padding: 16px;
        }
        .backup-modal {
          width: min(920px, 100%);
          max-height: min(86vh, 900px);
          overflow: auto;
          background: var(--card-background-color, #fff);
          border-radius: 12px;
          border: 1px solid var(--divider-color, #ddd);
          box-shadow: 0 8px 28px rgba(0, 0, 0, 0.18);
          padding: 16px 18px 14px;
        }
        .backup-modal-head {
          display: flex;
          justify-content: space-between;
          gap: 12px;
          align-items: flex-start;
          margin-bottom: 10px;
        }
        .backup-summary-grid {
          display: grid;
          grid-template-columns: repeat(auto-fit, minmax(120px, 1fr));
          gap: 8px;
          margin: 10px 0 12px;
        }
        .backup-summary-card {
          padding: 10px 12px;
          border-radius: 8px;
          background: var(--secondary-background-color, #f4f4f4);
        }
        .backup-summary-card strong {
          display: block;
          font-size: 1.1rem;
        }
        .backup-summary-card.destructive {
          background: #ffebee;
          color: #b71c1c;
        }
        .backup-diff-list {
          margin: 10px 0 0;
          padding: 0;
          list-style: none;
          max-height: 48vh;
          overflow: auto;
          border: 1px solid var(--divider-color, #ddd);
          border-radius: 8px;
        }
        .backup-diff-item {
          padding: 8px 10px;
          border-bottom: 1px solid var(--divider-color, #eee);
          font-size: 0.82rem;
        }
        .backup-diff-item:last-child { border-bottom: none; }
        .backup-diff-path {
          font-family: var(--code-font-family, monospace);
          word-break: break-word;
        }
        .backup-diff-kind {
          font-weight: 700;
          text-transform: uppercase;
          font-size: 0.72rem;
          margin-right: 6px;
        }
        .backup-diff-kind.added { color: #1b5e20; }
        .backup-diff-kind.removed { color: #b71c1c; }
        .backup-diff-kind.changed { color: #e65100; }
        .backup-diff-values {
          margin-top: 4px;
          font-family: var(--code-font-family, monospace);
          white-space: pre-wrap;
          word-break: break-word;
          opacity: 0.9;
        }
        .backup-modal-actions {
          display: flex;
          flex-wrap: wrap;
          gap: 8px;
          justify-content: flex-end;
          margin-top: 14px;
        }
        .mode-row { display: flex; flex-wrap: wrap; gap: 12px; margin-bottom: 12px; }
        .mode-row label { display: inline-flex; align-items: center; gap: 6px; margin: 0; }
        .scoped-only[hidden], .guest-only[hidden], .new-only[hidden], .existing-only[hidden],
        .finite-only[hidden] { display: none !important; }
        select[multiple] { min-height: 88px; max-width: 100%; }
        .translation-custom-pill {
          display: inline-flex;
          align-items: center;
          margin-left: 8px;
          padding: 2px 8px;
          border-radius: 999px;
          font-size: 11px;
          font-weight: 600;
          letter-spacing: 0.02em;
          color: var(--primary-text-color, #fff);
          background: color-mix(in srgb, var(--primary-color, #03a9f4) 24%, transparent);
          border: 1px solid color-mix(in srgb, var(--primary-color, #03a9f4) 45%, transparent);
          vertical-align: middle;
        }
        /* Devices page: rooms of compact device rows; a row opens in place to
           its entities, each with its tick, one name field and one tile. */
        .devices-toolbar { margin-bottom: 4px; }
        .devices-toolbar #related-search { flex: 1 1 220px; max-width: 340px; }
        .devices-toolbar #related-room-filter { width: auto; flex: 0 1 190px; }
        .devices-toolbar .status-chips,
        .devices-toolbar-row .status-chips { margin: 0; }
        .devices-toolbar-row {
          display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between;
          gap: 8px 12px; margin: 8px 0 4px;
        }
        .devices-status {
          display: inline-flex; flex-wrap: wrap; align-items: center; gap: 10px;
          font-size: 0.85rem; color: var(--f-muted);
        }
        .devices-status .warn { color: var(--warning-color, #c60); font-weight: 600; }
        .devices-group h2 { margin-top: 18px; }
        .devices-group > .field-hint { margin: -4px 0 8px; }
        .devices-device + .devices-device { border-top: 1px solid var(--f-border-soft); }
        .devices-row { display: flex; align-items: center; gap: 8px; padding-right: 12px; }
        .devices-row:hover,
        .devices-device.open > .devices-row { background: var(--f-fill); }
        .devices-row-main {
          flex: 1 1 auto; min-width: 0;
          display: flex; align-items: center; gap: 10px;
          padding: 9px 4px 9px 12px;
          border: none; border-radius: 0; background: transparent; text-align: left;
        }
        .devices-row-main:hover:not(:disabled) { background: transparent; }
        .devices-chevron::before {
          content: "▸"; display: inline-block; width: 12px; color: var(--f-muted);
          transition: transform 0.15s ease;
        }
        .devices-device.open .devices-chevron::before { transform: rotate(90deg); }
        .devices-row-text { display: grid; min-width: 0; }
        .devices-avail { flex: 0 0 auto; white-space: nowrap; cursor: help; }
        .devices-row-action { flex: 0 0 auto; padding: 4px 10px; font-size: 0.8rem; }
        .devices-switch {
          display: inline-flex; align-items: center; gap: 8px; margin: 0; flex: 0 0 auto;
          cursor: pointer; font-size: 0.82rem; color: var(--f-muted); white-space: nowrap;
        }
        .devices-switch input[type="checkbox"] {
          appearance: none; -webkit-appearance: none;
          position: relative; flex: 0 0 auto;
          width: 36px; height: 20px; max-width: none; margin: 0; padding: 0;
          border-radius: 999px; border: 1px solid var(--f-border);
          background: var(--f-fill-hover); cursor: pointer;
          transition: background 0.15s ease, border-color 0.15s ease;
        }
        .devices-switch input[type="checkbox"]::after {
          content: ""; position: absolute; top: 2px; left: 2px;
          width: 14px; height: 14px; border-radius: 50%;
          background: var(--f-text); opacity: 0.7;
          transition: transform 0.15s ease;
        }
        .devices-switch input[type="checkbox"]:checked {
          background: var(--f-accent); border-color: transparent;
        }
        .devices-switch input[type="checkbox"]:checked::after {
          transform: translateX(16px); background: #fff; opacity: 1;
        }
        .devices-switch input[type="checkbox"]:focus-visible {
          outline: 2px solid color-mix(in srgb, var(--f-accent) 60%, transparent);
          outline-offset: 2px;
        }
        .devices-body { padding: 0 0 6px; border-top: 1px solid var(--f-border-soft); }
        .devices-note { margin: 8px 14px 4px 50px; }
        .devices-entity {
          display: grid;
          grid-template-columns: 18px 28px minmax(130px, 1.2fr) minmax(150px, 1fr) minmax(100px, 0.8fr) 108px;
          grid-template-areas: "control icon text name tile extra";
          align-items: center; gap: 4px 10px;
          padding: 6px 14px 6px 22px;
        }
        .devices-entity + .devices-entity { border-top: 1px solid var(--f-border-soft); }
        .devices-entity-control { grid-area: control; display: inline-flex; }
        .devices-entity-control input,
        .devices-default input {
          width: 16px; max-width: none; margin: 0; padding: 0;
          border: none; background: transparent; flex: 0 0 auto;
        }
        .devices-entity > .related-icon-wrap { grid-area: icon; }
        .devices-entity-text { grid-area: text; display: grid; min-width: 0; }
        .devices-entity-text .related-primary { white-space: normal; overflow-wrap: anywhere; }
        .devices-entity-name { grid-area: name; min-width: 0; }
        .devices-entity-tile { grid-area: tile; min-width: 0; display: grid; }
        .devices-entity-extra { grid-area: extra; justify-self: end; }
        .devices-entity-extra button { padding: 4px 10px; font-size: 0.8rem; }
        .devices-name-input { max-width: none; padding: 5px 9px; font-size: 0.88rem; }
        .devices-name-na { font-size: 0.8rem; color: var(--f-muted); }
        .devices-tile-label {
          font-size: 0.66rem; font-weight: 600; text-transform: uppercase;
          letter-spacing: 0.05em; color: var(--f-muted);
        }
        .devices-tile-text {
          font-size: 0.85rem; font-weight: 600;
          overflow: hidden; text-overflow: ellipsis; white-space: nowrap;
        }
        .devices-default {
          display: inline-flex; align-items: center; gap: 5px; margin: 0;
          font-size: 0.75rem; color: var(--f-muted); white-space: nowrap; cursor: pointer;
        }
        .devices-default.on { color: var(--f-accent); font-weight: 600; }
        .devices-default input:disabled { cursor: default; }
        .devices-default input:disabled + span { opacity: 0.45; }
        .devices-entity .related-primary .translation-custom-pill { margin-left: 6px; }
        .devices-add { padding: 10px 14px; border-top: 1px solid var(--f-border-soft); }
        .devices-list > .devices-add:first-child { border-top: none; }
        .devices-add .field-hint { margin: 6px 0 0; }
        @media (max-width: 700px) {
          .devices-entity {
            grid-template-columns: 18px 28px minmax(0, 1fr) auto;
            row-gap: 6px;
            grid-template-areas:
              "control icon text extra"
              ". . name name"
              ". . tile tile";
            padding-left: 12px;
          }
          .devices-entity-tile { display: flex; gap: 6px; align-items: baseline; }
          .devices-switch-text { display: none; }
          .devices-row-text .related-secondary { white-space: normal; }
          .devices-note { margin-left: 12px; }
          .devices-toolbar #related-search,
          .devices-toolbar #related-room-filter { flex: 1 1 100%; max-width: none; }
        }
        .related-section {
          margin: 14px 0 18px;
          border: 1px solid var(--divider-color, #3b3b3b);
          border-radius: 10px;
          overflow: hidden;
          background: var(--card-background-color, #1f212b);
        }
        .related-header {
          display: flex;
          align-items: center;
          gap: 8px;
          padding: 10px 12px;
          border-bottom: 1px solid var(--divider-color, #3b3b3b);
          background: color-mix(in srgb, var(--card-background-color, #1f212b) 88%, #fff 12%);
          cursor: pointer;
        }
        .related-header input[type="checkbox"] {
          width: auto;
          max-width: none;
          flex: 0 0 auto;
          margin: 0;
          padding: 0;
        }
        .related-primary {
          display: block;
          font-size: 13px;
          font-weight: 600;
          line-height: 1.35;
          overflow: hidden;
          text-overflow: ellipsis;
          white-space: nowrap;
        }
        .related-secondary {
          display: block;
          margin-top: 2px;
          font-size: 11px;
          color: var(--secondary-text-color, #888);
          line-height: 1.3;
          overflow: hidden;
          text-overflow: ellipsis;
          white-space: nowrap;
        }
        .related-list {
          display: grid;
          gap: 0;
        }
        .related-list.hidden {
          display: none !important;
        }
        .related-row {
          display: flex;
          align-items: center;
          gap: 8px;
          margin: 0;
          padding: 8px 12px;
          border-top: 1px solid var(--divider-color, #2f2f2f);
          cursor: pointer;
        }
        .related-row input[type="checkbox"],
        .related-row input[type="radio"] {
          width: auto;
          max-width: none;
          flex: 0 0 auto;
          margin: 0;
          padding: 0;
          border: none;
          background: transparent;
          accent-color: var(--primary-color, #03a9f4);
        }
        .related-list .related-row:first-of-type {
          border-top: 0;
        }
        .entity-availability-flag {
          margin-left: 6px;
          vertical-align: middle;
        }
        .related-icon-wrap {
          flex: 0 0 28px;
          width: 28px;
          height: 28px;
          display: inline-flex;
          align-items: center;
          justify-content: center;
        }
        .related-header .related-icon-wrap {
          flex: 0 0 32px;
          width: 32px;
          height: 32px;
        }
        .related-icon-wrap state-icon,
        .related-icon-wrap ha-icon,
        .related-icon-wrap ha-device-icon {
          --mdc-icon-size: 24px;
          --iron-icon-width: 24px;
          --iron-icon-height: 24px;
          display: block;
        }
        .related-label-wrap {
          min-width: 0;
          flex: 1 1 auto;
        }
        .related-empty {
          padding: 12px;
          color: var(--secondary-text-color, #888);
          font-size: 13px;
        }
        #related-panel {
          padding-bottom: 16px;
        }
        .related-sticky-save {
          position: fixed;
          right: max(20px, env(safe-area-inset-right, 0px));
          bottom: max(20px, env(safe-area-inset-bottom, 0px));
          z-index: 20;
          display: flex;
          align-items: center;
          gap: 10px;
          pointer-events: none;
        }
        .related-sticky-save[hidden] {
          display: none !important;
        }
        .related-sticky-save button {
          pointer-events: auto;
          margin: 0;
          padding: 10px 22px;
          font-size: 14px;
          font-weight: 600;
          border-radius: 24px;
          border: none;
          cursor: pointer;
          background: var(--primary-color, #03a9f4);
          color: #fff;
          box-shadow: 0 4px 16px rgba(0, 0, 0, 0.35);
        }
        .related-sticky-save button:disabled {
          opacity: 0.55;
          cursor: default;
          box-shadow: 0 2px 8px rgba(0, 0, 0, 0.2);
        }
        .related-sticky-save button.danger {
          background: #c62828;
          color: #fff;
        }
        .related-sticky-save button.danger:hover:not(:disabled) {
          background: #b71c1c;
        }
        .related-sticky-save .related-saving-label {
          pointer-events: none;
          font-size: 13px;
          color: var(--secondary-text-color, #aaa);
          background: color-mix(in srgb, var(--card-background-color, #1f212b) 92%, transparent);
          padding: 6px 10px;
          border-radius: 8px;
        }
        .template-tab-row {
          display: flex;
          gap: 8px;
          flex-wrap: wrap;
          margin-bottom: 10px;
        }
        .template-tab-btn {
          border: 1px solid var(--divider-color, #ccc);
          background: var(--secondary-background-color, #f0f0f0);
          padding: 6px 10px;
          border-radius: 999px;
          cursor: pointer;
        }
        .template-tab-btn.active {
          background: var(--primary-color, #03a9f4);
          color: #fff;
          border-color: transparent;
        }
        .template-editor-layout {
          --template-pane-height: min(70vh, 680px);
          display: flex;
          gap: 14px;
          align-items: stretch;
          margin: 8px 0 14px;
          flex-wrap: wrap;
        }
        .template-editor-layout .template-entity-picker {
          margin: 0;
        }
        .template-entity-picker {
          width: min(420px, 48vw);
          min-width: 280px;
          height: var(--template-pane-height);
          box-sizing: border-box;
          display: flex;
          flex-direction: column;
        }
        .template-entity-picker .related-header {
          flex: 0 0 auto;
        }
        .template-entity-picker .related-list {
          flex: 1 1 auto;
          min-height: 0;
          overflow-y: auto;
          overscroll-behavior: contain;
        }
        .template-picker-device-row {
          background: rgba(255,255,255,0.06);
          border-top: 1px solid rgba(255,255,255,0.14);
          font-weight: 600;
        }
        .template-picker-entity-row {
          padding-left: 18px;
          cursor: pointer;
        }
        .template-picker-entity-row[aria-disabled="true"] {
          cursor: not-allowed;
          opacity: 0.55;
        }
        .template-phone {
          width: 320px;
          height: var(--template-pane-height);
          box-sizing: border-box;
          border-radius: 34px;
          padding: 14px;
          border: 1px solid var(--divider-color, #777);
          background: var(--secondary-background-color, #151820);
          box-shadow: 0 8px 20px rgba(0,0,0,0.35);
          display: flex;
          flex-direction: column;
        }
        .template-phone-notch {
          width: 90px;
          height: 10px;
          border-radius: 999px;
          background: rgba(255,255,255,0.22);
          margin: 0 auto 10px;
          flex: 0 0 auto;
        }
        .template-phone-screen {
          border-radius: 22px;
          background: rgba(255,255,255,0.06);
          flex: 1 1 auto;
          min-height: 0;
          padding: 10px;
          display: flex;
          flex-direction: column;
          gap: 8px;
          overflow-y: auto;
          overscroll-behavior: contain;
        }
        .template-phone-section {
          border: 1px solid rgba(255,255,255,0.13);
          border-radius: 12px;
          padding: 8px;
          background: rgba(0,0,0,0.18);
        }
        .template-phone-section.template-phone-section-active {
          border-color: var(--primary-color, #03a9f4);
          box-shadow: 0 0 0 1px color-mix(in srgb, var(--primary-color, #03a9f4) 45%, transparent);
        }
        .template-phone-section-head {
          font-size: 0.74rem;
          line-height: 1.2;
          text-transform: uppercase;
          letter-spacing: 0.03em;
          color: rgba(255,255,255,0.82);
        }
        .template-phone-section-head-row {
          display: flex;
          align-items: center;
          justify-content: space-between;
          gap: 8px;
          margin-bottom: 8px;
        }
        .template-phone-section-head[data-template-section-drag] {
          cursor: grab;
          touch-action: none;
        }
        .template-phone-section-head[data-template-section-drag]:active {
          cursor: grabbing;
        }
        .template-phone-section.is-dragging-source {
          opacity: 0.35;
        }
        .template-phone-section.is-drop-target {
          box-shadow: 0 0 0 2px var(--primary-color, #03a9f4);
        }
        .template-phone-section-drag-ghost {
          position: fixed;
          z-index: 1000;
          pointer-events: none;
          opacity: 0.94;
          transform: scale(1.02);
          box-shadow: 0 10px 28px rgba(0, 0, 0, 0.45);
          margin: 0;
          cursor: grabbing;
        }
        .template-phone-section-drag-ghost .template-phone-section-grid {
          display: none;
        }
        .template-phone-section-grid {
          display: grid;
          grid-template-columns: repeat(4, minmax(0, 1fr));
          grid-auto-rows: 40px;
          gap: 6px;
          align-items: stretch;
        }
        .template-phone-drop {
          grid-column: 1 / -1;
          border: 1px dashed rgba(255,255,255,0.25);
          border-radius: 8px;
          font-size: 0.72rem;
          text-align: center;
          padding: 5px 8px;
          opacity: 0.9;
          cursor: pointer;
          color: rgba(255,255,255,0.92);
          background: transparent;
        }
        .template-phone-drop:disabled {
          opacity: 0.45;
          cursor: not-allowed;
        }
        .template-phone-card {
          border-radius: 10px;
          border: 1px solid rgba(255,255,255,0.18);
          background: rgba(255,255,255,0.12);
          padding: 2px 3px;
          display: flex;
          flex-direction: column;
          justify-content: center;
          align-items: stretch;
          min-height: 0;
          overflow: hidden;
          grid-row: span 1;
          touch-action: none;
          cursor: grab;
          position: relative;
          transition: opacity 0.15s ease, box-shadow 0.15s ease, transform 0.15s ease;
        }
        .template-phone-card:active {
          cursor: grabbing;
        }
        .template-phone-card.is-dragging-source {
          opacity: 0.2;
          transform: scale(0.98);
        }
        .template-phone-card.is-drop-target {
          box-shadow: 0 0 0 2px var(--primary-color, #03a9f4);
          transform: scale(1.02);
        }
        .template-phone-card-drag-ghost {
          position: fixed;
          z-index: 1000;
          pointer-events: none;
          opacity: 0.94;
          transform: scale(1.04);
          box-shadow: 0 10px 28px rgba(0, 0, 0, 0.45);
          margin: 0;
          cursor: grabbing;
        }
        .template-phone-card[data-size="wide"],
        .template-phone-card[data-size="camera"] {
          grid-column: span 4;
        }
        .template-phone-card[data-size="threeQuarter"] {
          grid-column: span 3;
        }
        .template-phone-card[data-size="half"],
        .template-phone-card[data-size="square"],
        .template-phone-card[data-size="cameraHalf"] {
          grid-column: span 2;
        }
        .template-phone-card[data-size="square"],
        .template-phone-card[data-size="cameraHalf"],
        .template-phone-card[data-size="camera"] {
          grid-row: span 2;
        }
        .template-phone-card[data-size="mini"] {
          grid-column: span 1;
        }
        .template-phone-card-body {
          display: flex;
          flex-direction: column;
          align-items: center;
          justify-content: center;
          gap: 2px;
          flex: 1 1 auto;
          min-width: 0;
          min-height: 0;
          height: 100%;
          padding: 16px 18px 4px;
          text-align: center;
        }
        .template-phone-card[data-size="wide"] .template-phone-card-body,
        .template-phone-card[data-size="threeQuarter"] .template-phone-card-body,
        .template-phone-card[data-size="half"] .template-phone-card-body,
        .template-phone-card[data-size="mini"] .template-phone-card-body {
          flex-direction: row;
          align-items: center;
          justify-content: flex-start;
          gap: 4px;
          padding: 1px 17px 1px 23px;
          text-align: left;
        }
        .template-phone-card[data-size="mini"] .template-phone-card-body {
          justify-content: center;
          padding-left: 21px;
        }
        .template-phone-card[data-size="mini"] .template-phone-card-body .related-icon-wrap {
          display: none;
        }
        .template-phone-card-body .related-icon-wrap {
          flex: 0 0 auto;
          width: 18px;
          height: 18px;
        }
        .template-phone-card[data-size="wide"] .template-phone-card-body .related-icon-wrap,
        .template-phone-card[data-size="threeQuarter"] .template-phone-card-body .related-icon-wrap,
        .template-phone-card[data-size="half"] .template-phone-card-body .related-icon-wrap {
          width: 16px;
          height: 16px;
        }
        .template-phone-card-body .related-icon-wrap state-icon,
        .template-phone-card-body .related-icon-wrap ha-icon,
        .template-phone-card-body .related-icon-wrap ha-device-icon {
          --mdc-icon-size: 16px;
          --iron-icon-width: 16px;
          --iron-icon-height: 16px;
        }
        .template-phone-card[data-size="wide"] .template-phone-card-body .related-icon-wrap state-icon,
        .template-phone-card[data-size="threeQuarter"] .template-phone-card-body .related-icon-wrap state-icon,
        .template-phone-card[data-size="half"] .template-phone-card-body .related-icon-wrap state-icon,
        .template-phone-card[data-size="wide"] .template-phone-card-body .related-icon-wrap ha-icon,
        .template-phone-card[data-size="threeQuarter"] .template-phone-card-body .related-icon-wrap ha-icon,
        .template-phone-card[data-size="half"] .template-phone-card-body .related-icon-wrap ha-icon,
        .template-phone-card[data-size="wide"] .template-phone-card-body .related-icon-wrap ha-device-icon,
        .template-phone-card[data-size="threeQuarter"] .template-phone-card-body .related-icon-wrap ha-device-icon,
        .template-phone-card[data-size="half"] .template-phone-card-body .related-icon-wrap ha-device-icon {
          --mdc-icon-size: 14px;
          --iron-icon-width: 14px;
          --iron-icon-height: 14px;
        }
        .template-phone-card-title {
          font-size: 0.72rem;
          line-height: 1.2;
          font-weight: 600;
          overflow: hidden;
          display: -webkit-box;
          -webkit-box-orient: vertical;
          -webkit-line-clamp: 2;
          min-width: 0;
          width: 100%;
          word-break: break-word;
        }
        .template-phone-card[data-size="wide"] .template-phone-card-title,
        .template-phone-card[data-size="threeQuarter"] .template-phone-card-title,
        .template-phone-card[data-size="half"] .template-phone-card-title,
        .template-phone-card[data-size="mini"] .template-phone-card-title {
          display: block;
          -webkit-line-clamp: unset;
          -webkit-box-orient: unset;
          white-space: nowrap;
          text-overflow: ellipsis;
          word-break: normal;
          flex: 1 1 auto;
          width: auto;
          font-size: 0.68rem;
          line-height: 1.15;
        }
        .template-phone-card[data-size="square"] .template-phone-card-title,
        .template-phone-card[data-size="cameraHalf"] .template-phone-card-title,
        .template-phone-card[data-size="camera"] .template-phone-card-title {
          -webkit-line-clamp: 4;
        }
        .template-phone-card-size-btn,
        .template-phone-card-remove-btn {
          position: absolute;
          top: 2px;
          z-index: 2;
          cursor: pointer;
          font-size: 0.64rem;
          border-radius: 5px;
          border: 1px solid var(--divider-color, #bbb);
          padding: 0 4px;
          min-height: 0;
          line-height: 1.2;
          background: rgba(0, 0, 0, 0.35);
        }
        .template-phone-card-size-btn {
          left: 2px;
          font-variant-numeric: tabular-nums;
        }
        .template-phone-card-remove-btn {
          right: 2px;
          font-size: 0.7rem;
          padding: 0 5px;
        }
        .template-phone-card .card-sub {
          font-size: 0.74rem;
          line-height: 1.2;
          white-space: normal;
          overflow-wrap: anywhere;
          word-break: break-word;
        }
        .template-phone-card .related-icon-wrap {
          color: var(--primary-text-color, #fff);
          opacity: 0.95;
        }
      </style>
      <div id="restart-banner" class="restart-banner" role="status" aria-live="polite" hidden>
        <span class="restart-spinner" aria-hidden="true"></span>
        <div class="restart-banner-text">
          <span id="restart-banner-title" class="restart-banner-title">Restarting Home Assistant…</span>
          <span id="restart-banner-note" class="restart-banner-note"></span>
        </div>
        <button type="button" id="restart-banner-reload">Reload page</button>
      </div>
      <div class="panel-head">
        <div class="panel-head-lead">
        <div class="finest-mark" role="img" aria-label="Finest">
          <img src="/api/finest_app/static/brand/panel-logo.png" alt="" />
          <span class="finest-mark-text"></span>
        </div>
        <span class="finest-mark-rule" aria-hidden="true"></span>
        <div class="home-head">
          <div class="home-head-title">
            <h1 id="home-head-name">Finest</h1>
            <span id="home-head-type" class="home-chip" hidden></span>
          </div>
          <div id="home-head-meta" class="home-head-meta"></div>
          <div id="home-head-services" class="home-head-services" hidden></div>
        </div>
        </div>
        <div class="panel-search">
          <input id="panel-search" type="search" placeholder="Search settings…"
            autocomplete="off" spellcheck="false" />
          <div id="panel-search-results" class="panel-search-results" hidden></div>
        </div>
      </div>
      <nav class="main-tabs" aria-label="Finest settings">
        <button type="button" data-main-tab="installer" id="main-tab-installer" hidden>Installer</button>
        <button type="button" data-main-tab="settings" id="main-tab-settings">Home</button>
        <button type="button" data-main-tab="people" id="main-tab-people">People</button>
        <button type="button" data-main-tab="relay" id="main-tab-relay">Remote</button>
        <button type="button" data-main-tab="voice" id="main-tab-voice">Voice</button>
        <button type="button" data-main-tab="related" id="main-tab-related">Devices &amp; names</button>
        <button type="button" data-main-tab="appliances" id="main-tab-appliances">Automations</button>
        <button type="button" data-main-tab="push" id="main-tab-push">Notifications</button>
        <button type="button" data-main-tab="backups" id="main-tab-backups">Backups</button>
      </nav>
      <div id="devices-sub-tabs" class="sub-tabs" hidden>
        <button type="button" data-sub-tab="related" id="sub-tab-related">Devices</button>
        <button type="button" data-sub-tab="dashboard" id="sub-tab-dashboard">Starting dashboard</button>
      </div>
      <div id="error-area" hidden></div>
      <div id="owner-required-banner" class="owner-banner" role="alert" hidden>
        <span><strong>This home has no owner yet.</strong> Choose who owns it under Who runs this home, then Save. Until then nobody can be invited, connect a phone or sign in to the app.</span>
        <button type="button" id="owner-required-go">Choose the owner</button>
      </div>
      <div id="settings-panel" class="main-panel">
        <div id="ha-notices" class="ha-notices" hidden></div>
        <div class="form-section">
          <h3>Home</h3>
          <label for="settings-home-label">Home name <span class="required-mark">*</span></label>
          <input id="settings-home-label" type="text" maxlength="64" placeholder="e.g. My Home" required />
          <p class="field-hint">The app greets everyone with “Welcome to …”, unless they named the home themselves. Home Assistant's own name (Settings › System › General) is set to it too.</p>
          <label for="settings-lan-ssids">Home Wi-Fi names</label>
          <textarea id="settings-lan-ssids" rows="2" placeholder="Home5G, HomeIoT or one per line"></textarea>
          <p class="field-hint">On these networks the app talks to Home Assistant directly, which is faster. Put a name that contains a comma in double quotes. <a class="learn-more" href="https://docs.finest.rs/panel/home#home-wi-fi-names" target="_blank" rel="noopener noreferrer">Learn more</a></p>
        </div>
        <div class="form-section">
          <h3>Who runs this home</h3>
          <div class="role-columns">
            <div class="owner-role-section">
              <h4>Owner</h4>
              <p class="field-hint">A home has one owner, with every owner tool in the app.</p>
              <div id="settings-owner-checkboxes" class="role-checkbox-list">
                <p class="empty">Loading…</p>
              </div>
            </div>
            <div class="owner-role-section">
              <h4>Co-owners</h4>
              <p class="field-hint">Everything the owner can do, except change or remove the owner.</p>
              <div id="settings-co-owner-checkboxes" class="role-checkbox-list">
                <p class="empty">Loading…</p>
              </div>
            </div>
          </div>
          <p class="field-hint">The owner is not also a co-owner. Everyone else is invited from People. <a class="learn-more" href="https://docs.finest.rs/household" target="_blank" rel="noopener noreferrer">Who can do what</a></p>
        </div>
        <div class="form-section">
          <h3>Household</h3>
          <div class="checkbox-row">
            <input id="settings-resident-sharing" type="checkbox" />
            <label for="settings-resident-sharing">Residents may share their location</label>
          </div>
          <p class="field-hint">Off turns location sharing off for every resident. Owners always decide in the app.</p>
          <div class="checkbox-row">
            <input id="settings-alarm-engine" type="checkbox" />
            <label for="settings-alarm-engine">Alarm system</label>
          </div>
          <p class="field-hint">
            Arm, disarm and get alerted from the app, with the sensors you already have. Finest runs
            it on Alarmo, a proven Home Assistant alarm that comes with Finest, so there is nothing
            else to install. The first time, Home Assistant restarts once. When a Finest update
            brings a new copy of Alarmo, Finest asks you to restart instead; changes made by hand
            in custom_components/alarmo are replaced by Finest's copy. Turning it off stops
            Finest managing the alarm and leaves it installed.
            <a class="learn-more" href="https://docs.finest.rs/panel/home#alarm-system" target="_blank" rel="noopener noreferrer">Learn more</a>
          </p>
          <p class="settings-note" id="settings-alarm-conflict" hidden>
            Alarmo is already installed in this Home Assistant, so the Finest alarm can't be turned
            on: it would replace that Alarmo and take over its setup. Keep using your Alarmo, or
            remove it first. <a class="learn-more" href="https://docs.finest.rs/panel/home#if-you-already-use-alarmo" target="_blank" rel="noopener noreferrer">Why</a>
          </p>
          <p class="settings-note" id="settings-alarm-why-finest" hidden>
            We recommend Finest's copy. In the Alarmo you installed, anyone who can sign in to Home
            Assistant can change the alarm's settings and codes, nothing limits how many PINs
            someone can try, and Alarmo's notification actions disarm without asking for the PIN.
            Finest's copy closes all three, and Finest adds its alarm alert only when Alarm system
            is on. <a class="learn-more" href="https://docs.finest.rs/panel/home#finests-alarmo-or-your-own" target="_blank" rel="noopener noreferrer">Finest's Alarmo or your own</a>
          </p>
        </div>
        <div class="form-section">
          <h3>Family calendar in Home Assistant</h3>
          <p class="field-hint">The calendar lives in the app, where you decide who sees and edits it. A copy in Home Assistant ignores that: anyone who can sign in to Home Assistant can see it, and, with editing on, change it. People limited to chosen devices can only see it there, unless you gave them the calendar.</p>
          <div class="checkbox-row">
            <input id="settings-calendar-ha-entity" type="checkbox" />
            <label for="settings-calendar-ha-entity">Also show it in Home Assistant (read only)</label>
          </div>
          <div class="checkbox-row">
            <input id="settings-calendar-ha-editing" type="checkbox" />
            <label for="settings-calendar-ha-editing">Also allow editing it from Home Assistant</label>
          </div>
          <p class="field-hint">Editing needs the calendar shown in Home Assistant first. <a class="learn-more" href="https://docs.finest.rs/panel/home#family-calendar-in-home-assistant" target="_blank" rel="noopener noreferrer">Learn more</a></p>
        </div>
        <details class="fold ha-changes" id="ha-changes">
          <summary>What Finest changed in Home Assistant</summary>
          <p class="field-hint">
            Everything Finest created or changed in this Home Assistant, why, and how to undo it.
            Changes Finest makes on its own are also written to the logbook.
            <a class="learn-more" href="https://docs.finest.rs/reference#what-finest-changes-in-home-assistant" target="_blank" rel="noopener noreferrer">Learn more</a>
          </p>
          <div id="ha-changes-root"><p class="empty">Loading…</p></div>
          <div class="toolbar">
            <button type="button" id="ha-changes-refresh">Check again</button>
          </div>
        </details>
        <div class="toolbar sticky-save">
          <button type="button" class="primary" id="save-settings">Save</button>
          <span id="settings-saving" hidden>Saving…</span>
        </div>
      </div>
      <div id="installer-panel" class="main-panel" hidden>
        <div class="form-section" id="own-home-installer-code" hidden>
          <h3>Installer connection code</h3>
          <p class="field-hint">Only for a home a Finest installer is setting up: paste the code they gave you. It makes this home a Finest installation.</p>
          <div id="own-home-connection-slot"></div>
        </div>
        <p class="field-hint">For Finest installers and support: the version this home runs, what Finest changed in Home Assistant, its remote access, its Finest connection and the installation relay.</p>
        <div id="integration-updates-block" class="form-section">
          <h3>Finest version</h3>
          <p class="field-hint">
            Install another version of Finest for Home Assistant. The version you replace is kept,
            so you can go back to it until the next update.
          </p>
          <label for="integration-release-select">Version</label>
          <select id="integration-release-select" disabled>
            <option value="">Loading versions…</option>
          </select>
          <div class="toolbar">
            <button type="button" class="primary" id="install-integration-release" disabled>
              Install this version
            </button>
            <button type="button" class="primary" id="restart-home-assistant" hidden>
              Restart Home Assistant
            </button>
            <button type="button" id="restore-integration-rollback" hidden disabled>
              Go back to the previous version
            </button>
            <span id="integration-updates-loading" hidden>Loading…</span>
            <span id="integration-updates-busy" hidden>Working…</span>
          </div>
          <div id="integration-updates-status" class="status-card" hidden></div>
          <div id="integration-rollback-line" class="status-card" hidden></div>
        </div>
        <div class="form-section" id="installer-ha-changes">
          <h3>Changes to Home Assistant</h3>
          <p class="field-hint">
            What Finest set in Home Assistant itself on this installation: its addresses and the
            remote access add-on's proxy trust. Finest never restarts Home Assistant for these on
            its own; it says so here when a restart is needed.
          </p>
          <div id="installer-notices" class="ha-notices"></div>
          <div id="installer-core-changes"><p class="empty">Loading…</p></div>
        </div>
        <div class="form-section" id="installer-remote-access">
          <h3>Remote access</h3>
          <div id="access-summary" class="access-summary"></div>
          <ol id="access-steps" class="steps"></ol>
          <p class="field-hint"><a class="learn-more" href="https://docs.finest.rs/panel/connection#remote-access" target="_blank" rel="noopener noreferrer">How remote access works on an installation</a></p>
          <div class="toolbar">
            <button type="button" class="primary" id="access-setup">Set up remote access</button>
            <button type="button" id="refresh-nestfi-access">Check again</button>
            <span id="access-loading" hidden>Checking…</span>
            <span id="access-saving" hidden>Working…</span>
          </div>
          <p id="access-message" class="status-card" hidden></p>
          <details class="fold" id="access-details">
            <summary>Details</summary>
            <div id="access-derived" class="access-url-list field-hint"></div>
            <div id="access-traefik-status" class="status-card">
              <div class="status-card-head">
                <span class="status-card-title">Remote access add-on</span>
                <span class="badge warn">Checking…</span>
              </div>
            </div>
            <label for="access-wan-ip">Public IP address</label>
            <input id="access-wan-ip" type="text" inputmode="decimal" autocomplete="off"
              spellcheck="false" placeholder="e.g. 89.216.106.147" />
            <p class="field-hint">
              Only when this home reaches Finest through a private network (a VPN or a second
              router). Leave blank and Finest uses the address it sees.
            </p>
            <div class="toolbar">
              <button type="button" id="refetch-nestfi-access">Get the address from Finest again</button>
              <button type="button" id="ensure-nestfi-addons">Install the add-on</button>
              <button type="button" id="start-nestfi-traefik">Start the add-on</button>
            </div>
          </details>
        </div>
        <div class="form-section" id="installer-connection-section">
          <h3>Finest connection and status reports</h3>
          <p class="field-hint">This installation reports its health to Finest, which is how Finest support sees a problem before you do. A home the owner set up themselves sends no status reports. <a class="learn-more" href="https://docs.finest.rs/panel/connection#finest-connection-and-status-reports" target="_blank" rel="noopener noreferrer">Learn more</a></p>
          <div class="checkbox-row" id="stats-enabled-row">
            <input id="stats-enabled" type="checkbox" />
            <label for="stats-enabled">Send status reports to Finest</label>
          </div>
          <div id="stats-status-line" class="status-card" hidden></div>
          <div id="installer-connection-slot">
            <div id="stats-installer-fields">
            <div id="installer-connection">
              <label for="stats-backend-url">Finest server address</label>
              <input id="stats-backend-url" type="url" placeholder="https://analytics.finest.rs" />
              <p class="field-hint">Leave as it is unless Finest support gives you another address.</p>
              <label for="stats-home-token">Connection code</label>
              <!--
                Not type=password: password managers treat that (+ "token" labels) as a
                login field and autofill on load. text + ignore attrs + readonly-until-
                focus avoids that while still masking via .secret-paste.
              -->
              <input
                id="stats-home-token"
                class="secret-paste"
                type="text"
                name="finest-stats-home-api-secret"
                autocomplete="off"
                autocapitalize="off"
                autocorrect="off"
                spellcheck="false"
                data-1p-ignore="true"
                data-lpignore="true"
                data-bwignore="true"
                data-form-type="other"
                readonly
                placeholder="Paste the one-time code from Finest"
              />
              <p id="stats-home-token-hint" class="field-hint">Leave blank to keep the current code.</p>
              <div id="stats-interval-row">
                <label for="stats-report-interval">Send a status report every (minutes)</label>
                <input id="stats-report-interval" type="number" min="5" max="1440" value="60" />
              </div>
            </div>
            <div id="stats-test-line" class="status-card" hidden></div>
            <div class="toolbar">
              <button type="button" class="primary" id="save-stats-settings" hidden>Save</button>
              <button type="button" id="test-stats-connection">Test the connection</button>
              <span id="stats-settings-saving" hidden>Saving…</span>
              <span id="stats-settings-testing" hidden>Testing…</span>
              <span id="stats-settings-loading" hidden>Loading…</span>
            </div>
            </div>
          </div>
        </div>
        <div class="form-section">
          <h3>Android passkeys</h3>
          <p class="field-hint">
            Android app signatures this home accepts for passkey sign-in. Each one must also be in the shared
            <a href="https://ui.nestfi.rs/.well-known/assetlinks.json" target="_blank" rel="noopener noreferrer">app links file</a>.
          </p>
          <div class="checkbox-row">
            <input id="access-include-debug-android-certs" type="checkbox" />
            <label for="access-include-debug-android-certs">Accept test builds of the Android app</label>
          </div>
          <p class="field-hint">Leave off except on Finest's own test homes.</p>
          <label for="access-android-sha256-certs">Signatures (SHA-256, one per line)</label>
          <textarea id="access-android-sha256-certs" rows="3" spellcheck="false" autocomplete="off"
            placeholder="AA:BB:CC:…"></textarea>
          <div class="toolbar">
            <button type="button" class="primary" id="save-access-android-certs" hidden>Save signatures</button>
            <span id="access-android-certs-saving" hidden>Saving…</span>
          </div>
        </div>
      </div>
      <div id="relay-panel" class="main-panel" hidden>
        <div class="form-section" id="finest-remote" hidden>
          <h3 id="finest-remote-heading">Remote access</h3>
          <p class="field-hint" id="finest-remote-intro-installation" hidden>
            How the Finest app reaches this home away from home. Only the home's owner sees this.
          </p>
          <p class="field-hint" id="finest-remote-intro">
            How the Finest app reaches this home away from home. With Finest Direct or Finest
            Remote it uses this home's own Finest address, encrypted all the way into this Home
            Assistant with its own certificate: nobody on the way can read it, Finest included.
            Only the home's owner sees this.
          </p>
          <div class="checkbox-row" id="finest-remote-switch">
            <input id="finest-remote-enabled" type="checkbox" />
            <label for="finest-remote-enabled">Use Finest Remote</label>
          </div>
          <div id="finest-remote-modes" class="choice-list" role="radiogroup" aria-label="Remote access" hidden></div>
          <p class="field-hint" id="finest-remote-modes-note" hidden></p>
          <div id="finest-remote-status" class="status-card" hidden></div>
          <div id="finest-remote-port" hidden>
            <label for="finest-remote-port-input">Finest Direct port on this machine</label>
            <div class="input-with-action finest-remote-port-row">
              <input id="finest-remote-port-input" type="number" inputmode="numeric" min="1024" max="65535" />
              <button type="button" id="finest-remote-port-save">Save port</button>
            </div>
            <p class="field-hint" id="finest-remote-port-hint"></p>
          </div>
          <div class="toolbar">
            <button type="button" class="primary" id="finest-remote-ha-url-action" hidden></button>
            <button type="button" id="finest-remote-refresh">Check again</button>
            <span id="finest-remote-busy" hidden>Working…</span>
            <span id="finest-remote-ha-url-message" class="finest-remote-error" role="alert" hidden></span>
          </div>
        </div>
        <div class="form-section" id="camera-relay">
          <h3>Camera relay</h3>
          <p class="field-hint">
            Live camera video goes straight from Home Assistant to the phone when it can. Some
            networks (mobile data, hotel Wi-Fi) block that, and the video then needs a relay
            (a TURN server) in between. <a class="learn-more" href="https://docs.finest.rs/camera-relay" target="_blank" rel="noopener noreferrer">Learn more</a>
          </p>
          <div id="camera-relay-ha-cloud" class="status-card tone-ok" hidden></div>
          <div id="camera-relay-finest-remote" class="status-card tone-warn" hidden></div>
          <div id="camera-relay-options" class="choice-list" role="radiogroup" aria-label="Camera relay"></div>
          <div id="camera-relay-auto" class="relay-own" hidden>
            <div id="webrtc-access-gate" class="status-card" hidden></div>
            <div id="webrtc-config-root">
              <p class="field-hint" id="webrtc-off-hint" hidden>Select Save below to turn it on. Finest fills these in.</p>
              <div id="webrtc-enabled-fields">
                <p class="field-hint">Finest fills all of this in; change it only when support asks. Remove any WebRTC settings you added to the Home Assistant configuration by hand.</p>
                <div class="field-row">
                  <div class="grow">
                    <label for="webrtc-listening-ip">Home network address</label>
                    <input id="webrtc-listening-ip" type="text" autocomplete="off" placeholder="192.168.1.10" />
                  </div>
                  <div class="grow">
                    <label for="webrtc-external-ip">Public address</label>
                    <input id="webrtc-external-ip" type="text" autocomplete="off" placeholder="From remote access" readonly />
                  </div>
                </div>
                <div class="field-row">
                  <div class="grow">
                    <label for="webrtc-turn-username">Relay username</label>
                    <input id="webrtc-turn-username" type="text" autocomplete="off" placeholder="finest" />
                  </div>
                  <div class="grow">
                    <label for="webrtc-turn-password">Relay password</label>
                    <input id="webrtc-turn-password" class="secret-paste" type="text"
                      name="finest-webrtc-turn-password" autocomplete="off" autocapitalize="off"
                      autocorrect="off" spellcheck="false" data-1p-ignore="true" data-lpignore="true"
                      data-bwignore="true" data-form-type="other" placeholder="Required" />
                  </div>
                </div>
                <label for="webrtc-turn-realm">Relay name</label>
                <input id="webrtc-turn-realm" type="text" autocomplete="off" placeholder="From remote access" readonly />
                <div class="field-row">
                  <div class="grow">
                    <label for="webrtc-min-port">Lowest port</label>
                    <input id="webrtc-min-port" type="number" min="1024" max="65535" value="48000" />
                  </div>
                  <div class="grow">
                    <label for="webrtc-max-port">Highest port</label>
                    <input id="webrtc-max-port" type="number" min="1024" max="65535" value="49000" />
                  </div>
                  <div class="grow">
                    <label for="webrtc-listen">go2rtc port</label>
                    <input id="webrtc-listen" type="text" autocomplete="off" placeholder=":18555" />
                  </div>
                </div>
              </div>
              <div id="webrtc-coturn-status" class="status-card">
                <div class="status-card-head">
                  <span class="status-card-title">Coturn add-on</span>
                  <span class="badge warn">Checking…</span>
                </div>
              </div>
              <div id="webrtc-lan-dns-status" class="status-card">
                <div class="status-card-head">
                  <span class="status-card-title">Home network address</span>
                  <span class="badge warn">Checking…</span>
                </div>
              </div>
              <div id="webrtc-port-forwards" hidden>
                <h4>Ports to forward on the router</h4>
                <ul id="webrtc-port-forwards-list"></ul>
              </div>
              <div class="toolbar">
                <button type="button" class="primary" id="save-webrtc-settings">Save</button>
                <button type="button" class="primary" id="restart-ha-webrtc" hidden>Restart Home Assistant</button>
                <button type="button" id="refresh-webrtc-settings">Check again</button>
                <span id="webrtc-settings-saving" hidden>Saving…</span>
                <span id="webrtc-settings-loading" hidden>Loading…</span>
              </div>
              <div id="webrtc-save-message" class="status-card" hidden></div>
            </div>
          </div>
          <div id="camera-relay-addon" class="relay-own" hidden>
            <label for="camera-relay-address">Your home's public address</label>
            <input id="camera-relay-address" type="text" autocomplete="off" spellcheck="false"
              placeholder="myhome.duckdns.org or 93.87.12.34" />
            <p class="field-hint">
              A dynamic DNS name if your internet address changes; the relay follows it. Save installs the
              Coturn add-on and starts it. This machine's home network address, the username and the
              password are picked automatically unless you set them below.
              <a class="learn-more" href="https://docs.finest.rs/camera-relay#self-hosted-relay" target="_blank" rel="noopener noreferrer">What you need</a>
            </p>
            <div id="camera-relay-addon-forwards" hidden>
              <h4>Ports to forward on the router</h4>
              <ul id="camera-relay-addon-forwards-list"></ul>
              <p class="field-hint">Set these up before you test; the relay cannot be reached without them.</p>
            </div>
            <div id="camera-relay-addon-advanced">
              <div class="field-row">
                <div class="grow">
                  <label for="camera-relay-addon-username">Relay username</label>
                  <input id="camera-relay-addon-username" type="text" autocomplete="off" spellcheck="false" placeholder="Picked automatically" />
                </div>
                <div class="grow">
                  <label for="camera-relay-addon-password">Relay password</label>
                  <input id="camera-relay-addon-password" class="secret-paste" type="text"
                    name="finest-camera-relay-addon-secret" autocomplete="off" autocapitalize="off"
                    autocorrect="off" spellcheck="false" data-1p-ignore="true" data-lpignore="true"
                    data-bwignore="true" data-form-type="other" placeholder="Made automatically" />
                </div>
              </div>
              <p class="field-hint">Leave them empty to have them made for you. A password needs at least 12 characters and no spaces; an empty one keeps the current password. The app gets both from Home Assistant, so nobody types them on a phone.</p>
              <div class="field-row">
                <div class="grow">
                  <label for="camera-relay-addon-min-port">Lowest relay port</label>
                  <input id="camera-relay-addon-min-port" type="number" min="1024" max="65535" placeholder="48000" />
                </div>
                <div class="grow">
                  <label for="camera-relay-addon-max-port">Highest relay port</label>
                  <input id="camera-relay-addon-max-port" type="number" min="1024" max="65535" placeholder="49000" />
                </div>
              </div>
              <p class="field-hint">The relay always listens on port 3478; the video itself uses this range. Pick a range nothing else on this machine uses.</p>
              <label for="camera-relay-addon-listening-ip">This machine's home network address</label>
              <input id="camera-relay-addon-listening-ip" type="text" autocomplete="off" spellcheck="false" placeholder="Found automatically" />
              <p class="field-hint" id="camera-relay-addon-listening-hint">Only for a machine with more than one network: the address your router forwards to. Leave it empty to have it found automatically.</p>
            </div>
            <div id="camera-relay-addon-status" class="status-card" hidden></div>
          </div>
          <div id="camera-relay-own" class="relay-own" hidden>
            <div class="field-row">
              <div class="grow">
                <label for="camera-relay-host">Relay address</label>
                <input id="camera-relay-host" type="text" autocomplete="off" spellcheck="false"
                  placeholder="relay.example.com" />
              </div>
              <div>
                <label for="camera-relay-port">Port</label>
                <input id="camera-relay-port" type="number" min="1" max="65535" placeholder="3478" />
              </div>
            </div>
            <div class="checkbox-row">
              <input id="camera-relay-tls" type="checkbox" />
              <label for="camera-relay-tls">Encrypted (TLS, usually port 5349 or 443)</label>
            </div>
            <div class="field-row">
              <div class="grow">
                <label for="camera-relay-username">Username</label>
                <input id="camera-relay-username" type="text" autocomplete="off" spellcheck="false" />
              </div>
              <div class="grow">
                <label for="camera-relay-password">Password</label>
                <input id="camera-relay-password" class="secret-paste" type="text"
                  name="finest-camera-relay-secret" autocomplete="off" autocapitalize="off"
                  autocorrect="off" spellcheck="false" data-1p-ignore="true" data-lpignore="true"
                  data-bwignore="true" data-form-type="other" />
              </div>
            </div>
            <p class="field-hint">
              Your own Coturn, or a TURN service such as Cloudflare, Twilio or Metered. The relay
              must be reachable from the internet; Finest does not set up its name, ports or certificate.
              <a class="learn-more" href="https://docs.finest.rs/camera-relay#external-relay" target="_blank" rel="noopener noreferrer">How to run one, and the ports to forward</a>
            </p>
          </div>
          <div class="toolbar">
            <button type="button" class="primary" id="camera-relay-save" hidden>Save</button>
            <button type="button" class="primary" id="camera-relay-restart" hidden>Restart Home Assistant</button>
            <span id="camera-relay-busy" hidden>Saving…</span>
          </div>
          <div id="camera-relay-message" class="status-card" hidden></div>
        </div>
      </div>
      <div id="push-panel" class="main-panel" hidden>
        <p class="field-hint">
          Notifications reach each phone through Finest, end-to-end encrypted: only that phone
          can read them, Finest cannot. <a class="learn-more" href="https://docs.finest.rs/panel/notifications" target="_blank" rel="noopener noreferrer">Learn more</a>
        </p>
        <div class="toolbar">
          <button type="button" id="refresh-push-credentials">Check again</button>
          <span id="push-credentials-loading" hidden>Loading…</span>
        </div>
        <div id="push-credentials-status" class="status-card">
          <div class="status-card-head">
            <span class="status-card-title">Connection to Finest</span>
            <span class="badge warn">Loading…</span>
          </div>
        </div>
        <div id="push-credentials-message" class="status-card" hidden></div>
        <div id="push-admin-root"></div>
      </div>
      <div id="backups-panel" class="main-panel" hidden>
        <div class="backup-section">
          <p class="field-hint">Backs up Finest's settings (people, dashboards, automations), not Home Assistant itself. Backups you make by hand stay until you delete them. <a class="learn-more" href="https://docs.finest.rs/panel/backups" target="_blank" rel="noopener noreferrer">Learn more</a></p>
          <div class="form-section">
            <h3>Automatic backups</h3>
            <div class="checkbox-row">
              <input id="backup-settings-enabled" type="checkbox" checked />
              <label for="backup-settings-enabled">Back up every day</label>
            </div>
            <div class="checkbox-row" id="backup-cloud-upload-row">
              <input id="backup-settings-cloud-upload" type="checkbox" />
              <label for="backup-settings-cloud-upload">Also keep a copy in the Finest cloud</label>
            </div>
            <p id="backup-cloud-upload-hint" class="field-hint">
              So the home can be restored even if this machine fails.
            </p>
            <p id="backup-cloud-upload-blocked" class="settings-note" hidden>
              Finest has turned off backup uploads for this home.
            </p>
            <label for="backup-settings-max-count">Daily backups to keep</label>
            <input id="backup-settings-max-count" type="number" min="1" max="30" value="7" />
            <label for="backup-settings-hour">Time of day</label>
            <div class="backup-row-actions">
              <input id="backup-settings-hour" type="number" min="0" max="23" value="1" aria-label="Hour" />
              <span>:</span>
              <input id="backup-settings-minute" type="number" min="0" max="59" value="0" aria-label="Minute" />
            </div>
            <div class="toolbar">
              <button type="button" class="primary" id="save-config-backup-settings">Save</button>
              <span id="config-backup-settings-saving" hidden>Saving…</span>
            </div>
          </div>
          <h3>Backups</h3>
          <div class="toolbar">
            <button type="button" id="refresh-config-backups">Refresh</button>
            <button type="button" class="primary" id="create-config-backup">Back up now</button>
            <span id="config-backups-loading" hidden>Loading…</span>
            <span id="config-backup-manual-busy" hidden>Creating…</span>
          </div>
          <div id="config-backups-root">
            <p class="empty">Loading backups…</p>
          </div>
        </div>
      </div>
      <div id="config-backup-modal" class="backup-modal-backdrop" hidden>
        <div class="backup-modal" role="dialog" aria-modal="true" aria-labelledby="config-backup-modal-title">
          <div class="backup-modal-head">
            <div>
              <h2 id="config-backup-modal-title">Restore preview</h2>
              <p id="config-backup-modal-subtitle" class="field-hint"></p>
            </div>
            <button type="button" id="close-config-backup-modal">Close</button>
          </div>
          <div id="config-backup-diff-summary"></div>
          <details id="config-backup-diff-details">
            <summary>Show every change</summary>
            <ul id="config-backup-diff-list" class="backup-diff-list"></ul>
          </details>
          <div class="backup-modal-actions">
            <button type="button" id="cancel-config-backup-restore">Cancel</button>
            <button type="button" class="primary danger" id="confirm-config-backup-restore">Restore</button>
          </div>
        </div>
      </div>
      <div id="delete-slot-modal" class="backup-modal-backdrop" hidden>
        <div class="backup-modal" role="dialog" aria-modal="true" aria-labelledby="delete-slot-modal-title">
          <div class="backup-modal-head">
            <div>
              <h2 id="delete-slot-modal-title">Delete from Finest</h2>
              <p id="delete-slot-modal-subtitle" class="field-hint"></p>
            </div>
            <button type="button" id="close-delete-slot-modal">Close</button>
          </div>
          <p class="field-hint">
            Removes this person from Finest, along with their passkeys and invite, and signs out
            every device. This works even if their Home Assistant person or login is already gone.
          </p>
          <label for="delete-slot-ha-action">Home Assistant login</label>
          <select id="delete-slot-ha-action">
            <option value="disable">Disable it: the account stays but cannot sign in</option>
            <option value="keep">Keep it: it can be linked to Finest again later</option>
            <option value="delete">Delete it: remove the account completely</option>
          </select>
          <p class="field-hint">
            An administrator or owner account is never deleted, whichever option is chosen.
          </p>
          <p class="field-hint" id="delete-slot-sessions-hint">
            Disable or Delete: This also signs them out of Home Assistant everywhere, including the Home Assistant app and any access tokens. Keep: only their Finest sign-ins end; their other Home
            Assistant sessions stay. This also removes their phones from Home Assistant's Mobile App integration, including their location history.
          </p>
          <div class="checkbox-row">
            <input id="delete-slot-person" type="checkbox" />
            <label for="delete-slot-person">Also delete the Home Assistant person</label>
          </div>
          <p class="field-hint">
            Off by default, because a person often has device trackers and location history worth
            keeping after they leave Finest.
          </p>
          <label for="delete-slot-confirm">Type <code id="delete-slot-key-hint"></code> to confirm</label>
          <input id="delete-slot-confirm" type="text" autocomplete="off" spellcheck="false" />
          <div class="backup-modal-actions">
            <button type="button" id="cancel-delete-slot">Cancel</button>
            <button type="button" class="primary danger" id="confirm-delete-slot" disabled>Delete</button>
          </div>
        </div>
      </div>
      <div id="packages-line-modal" class="backup-modal-backdrop" hidden>
        <div class="backup-modal" role="dialog" aria-modal="true" aria-labelledby="packages-line-title">
          <div class="backup-modal-head">
            <div>
              <h2 id="packages-line-title">One line in configuration.yaml</h2>
              <p class="field-hint">
                Home Assistant reads the camera relay from packages/finest_webrtc.yaml only when
                configuration.yaml loads the packages folder, and yours does not yet. This is what
                would be added:
              </p>
            </div>
            <button type="button" id="close-packages-line-modal">Close</button>
          </div>
          <pre id="packages-line-text" class="packages-line-text"></pre>
          <p class="field-hint">
            Finest marks the line “# added by Finest” and takes it out again if you remove Finest.
            <a class="learn-more" href="https://docs.finest.rs/camera-relay#the-line-in-configurationyaml" target="_blank" rel="noopener noreferrer">Learn more</a>
          </p>
          <p class="field-hint" id="packages-line-waiting" hidden></p>
          <div class="backup-modal-actions">
            <button type="button" id="packages-line-self">I'll add it myself</button>
            <button type="button" id="packages-line-check" hidden>Check again</button>
            <button type="button" class="primary" id="packages-line-add">Add it for me</button>
          </div>
        </div>
      </div>
      <div id="related-panel" class="main-panel" hidden>
        <p class="field-hint">Switch on what the household sees in the app. Open a device to hide single entities, or to rename one where Home Assistant's name is not enough; those are marked <span class="translation-custom-pill">Custom</span>. Changes save as you go. <a class="learn-more" href="https://docs.finest.rs/panel/devices" target="_blank" rel="noopener noreferrer">Learn more</a></p>
        <div class="toolbar devices-toolbar">
          <input id="related-search" type="search" placeholder="Search devices, entities or names" aria-label="Search devices, entities or names" />
          <select id="related-room-filter" aria-label="Room">
            <option value="">All rooms</option>
          </select>
          <div class="status-chips" id="translation-locale-picker" role="group" aria-label="Language of the names">
            <button type="button" data-locale="en">English</button>
            <button type="button" data-locale="sr">Serbian</button>
          </div>
        </div>
        <div class="devices-toolbar-row">
          <div class="status-chips" id="related-filter-chips" role="group" aria-label="Show">
            <button type="button" data-related-filter="all" class="active">All</button>
            <button type="button" data-related-filter="shown">In the app</button>
            <button type="button" data-related-filter="hidden">Hidden</button>
            <button type="button" data-related-filter="custom">Custom names</button>
          </div>
          <span class="devices-status">
            <span id="related-loading" hidden>Loading…</span>
            <span id="related-save-status" role="status" aria-live="polite"></span>
            <button type="button" class="link-like" id="related-save-retry" hidden>Try again</button>
            <button type="button" id="refresh-related">Refresh</button>
          </span>
        </div>
        <p id="translation-permission-hint" class="field-hint" hidden>You can look, but only owners can change names.</p>
        <div id="related-root"></div>
      </div>
      <div id="appliances-panel" class="main-panel" hidden>
        <p class="field-hint">
          Ready-made automations Finest sets up and keeps working. You choose only what
          Finest cannot know, such as which plug, camera or lock; the household turns each
          one on or off in the app. <a class="learn-more" href="https://docs.finest.rs/automations" target="_blank" rel="noopener noreferrer">Learn more</a>
        </p>
        <div id="appliances-root"></div>
        <div class="row-actions" id="sysauto-add-bar"></div>
        <div id="appliance-editor" hidden></div>
      </div>
      <div id="people-panel" class="main-panel" hidden>
        <div class="toolbar">
          <button type="button" class="primary" id="open-invite-modal">Invite someone</button>
          <button type="button" id="refresh-dashboard">Refresh</button>
          <span id="dashboard-loading" hidden>Loading…</span>
          <span id="invite-owner-required" class="meta-warn" hidden>Choose this home's owner first, on the Home tab.</span>
        </div>
        <div class="status-chips" id="people-status-chips">
          <button type="button" data-status-filter="all" class="active">All</button>
          <button type="button" data-status-filter="active">Active</button>
          <button type="button" data-status-filter="paused">Paused</button>
          <button type="button" data-status-filter="expired">Expired</button>
          <button type="button" data-status-filter="revoked">Ended</button>
        </div>
        <p class="field-hint">Everyone who uses the Finest app here. Open a row for their phones and what they can do. <a class="learn-more" href="https://docs.finest.rs/panel/people" target="_blank" rel="noopener noreferrer">Learn more</a></p>
        <div id="invite-qr-modal" class="invite-modal-backdrop invite-qr-backdrop" hidden>
          <div class="invite-modal invite-qr-modal" role="dialog" aria-modal="true" aria-labelledby="invite-qr-title">
            <div class="invite-modal-head">
              <div>
                <h2 id="invite-qr-title">Scan with the Finest app</h2>
                <p id="invite-qr-subtitle" class="field-hint"></p>
              </div>
              <button type="button" id="close-invite-qr">Close</button>
            </div>
            <div id="people-qr-result"></div>
          </div>
        </div>
        <div id="people-root"></div>
        <div id="invite-modal" class="invite-modal-backdrop" hidden>
          <div class="invite-modal" role="dialog" aria-modal="true" aria-labelledby="invite-modal-title">
            <div class="invite-modal-head">
              <div>
                <h2 id="invite-modal-title">Invite someone</h2>
                <p id="invite-modal-subtitle" class="field-hint"></p>
              </div>
              <button type="button" id="close-invite-modal">Close</button>
            </div>
            <div id="invite-new-section" class="form-section">
              <h3>Who</h3>
              <label for="invite-display-name">Name</label>
              <input id="invite-display-name" type="text" placeholder="As the app shows it, e.g. Jelena" />
              <details class="fold">
                <summary>Sign-in name</summary>
                <label for="invite-username">Sign-in name (optional)</label>
                <input id="invite-username" type="text" placeholder="Made from the name if left blank" />
                <p class="field-hint">
                  Letters, numbers, _, - and . only. If someone already signs in to Home Assistant
                  with this name, the invite gives that account Finest access instead of making a new one.
                  That login keeps its name in Home Assistant.
                </p>
                <div class="checkbox-row">
                  <input id="invite-rename-linked" type="checkbox" />
                  <label for="invite-rename-linked" id="invite-rename-linked-label">Also rename them to the name above</label>
                </div>
                <p class="field-hint">Only for an existing login: renames it and its person in Home Assistant too.</p>
              </details>
              <p class="field-hint">Next you get a QR code; they scan it with the Finest app, and that phone is signed in.</p>
              <p class="field-hint">Finest gives their Home Assistant login a random password nobody knows; they sign in with a passkey.</p>
            </div>
            <div class="form-section">
              <h3>Access</h3>
              <label for="invite-kind">They are</label>
              <select id="invite-kind">
                <option value="guest">A guest: only what you give them, for as long as you say</option>
                <option value="resident">A resident: lives here, the whole home</option>
                <option value="co_owner">A co-owner: runs the home with you</option>
              </select>
              <p class="field-hint" id="invite-kind-locked-hint" hidden>
                This cannot change after the invite is made.
              </p>
              <p class="field-hint privileged-only" hidden>
                They get every owner tool in the app, and join with a QR code like everyone else.
              </p>
              <div class="not-privileged">
                <div class="checkbox-row">
                  <input id="invite-local-only" type="checkbox" checked />
                  <label for="invite-local-only">Local Access Only</label>
                </div>
                <p class="field-hint">
                  They can use the app only on your home Wi-Fi. Home Assistant also refuses
                  their sign-in from outside, including through Home Assistant Link or Tailscale.
                  On by default for guests, off for residents.
                </p>
              </div>
              <div class="guest-only">
                <div class="checkbox-row">
                  <input id="invite-share-all-residents" type="checkbox" />
                  <label for="invite-share-all-residents">They see everyone on the family map</label>
                </div>
                <label for="invite-residents">Or only these people on the map</label>
                <select id="invite-residents" class="chip-select" multiple></select>
              </div>
            </div>
            <div class="form-section">
              <h3>What they can control</h3>
              <div class="checkbox-row">
                <input id="invite-permissions-all" type="checkbox" />
                <label for="invite-permissions-all">Everything</label>
              </div>
              <div class="scoped-only" id="invite-scoped-fields">
                <label for="invite-domains">Kinds of device (commas or one per line)</label>
                <textarea id="invite-domains" rows="2" placeholder="light, switch, cover, climate"></textarea>
                <p class="field-hint">Home Assistant's device types: light, switch, cover (blinds), climate, lock, media_player…</p>
                <label for="invite-areas">These rooms</label>
                <select id="invite-areas" class="chip-select" multiple></select>
                <p class="field-hint">Every device placed in these rooms in Home Assistant. Something without a device, or moved to another room than its device, needs to be a single device.</p>
                <div id="invite-doors-section">
                  <label for="invite-doors">These doors</label>
                  <select id="invite-doors" class="chip-select" multiple></select>
                  <p class="field-hint">They can open these doors from the app's doorbell and camera views, however each one opens (a lock or a script), and they hear its ring. A door's lock under Single devices opens it too.</p>
                </div>
                <label for="invite-entities">Single devices (entity IDs, commas or one per line)</label>
                <textarea id="invite-entities" rows="2" placeholder="light.kitchen"></textarea>
                <p class="field-hint">Choose at least one, or tick Everything; an invite with none of these controls nothing.</p>
                <p class="field-hint" id="invite-limits-enforced">
                  Home Assistant itself holds them to this, in a group of their own: everything
                  else in the home they can see but not control, from the app, from Home
                  Assistant, or by voice.
                </p>
                <p class="field-hint warn" id="invite-admin-hint" hidden>
                  This person is a Home Assistant administrator, so only the app limits them.
                </p>
              </div>
            </div>
            <div class="form-section not-privileged" id="invite-voice-section">
              <h3>Voice</h3>
              <div class="checkbox-row">
                <input id="invite-voice" type="checkbox" />
                <label for="invite-voice">Can use voice</label>
              </div>
              <p class="field-hint">Shows the microphone in their app.<span id="invite-voice-limited-hint"> By voice, too, they control only the devices they're given.</span></p>
              <p class="field-hint" id="invite-voice-owner-only" hidden>Only an owner can change this.</p>
            </div>
            <div class="form-section guest-only" id="invite-period-section">
              <h3>For how long</h3>
              <div id="invite-current-end" hidden>
                <p class="field-hint" id="invite-current-end-text"></p>
                <div class="checkbox-row">
                  <input id="invite-new-end" type="checkbox" />
                  <label for="invite-new-end">Set a new end, counted from now</label>
                </div>
              </div>
              <div class="checkbox-row" id="invite-indefinite-row">
                <input id="invite-indefinite" type="checkbox" checked />
                <label for="invite-indefinite">Until you end it</label>
              </div>
              <div class="finite-only" id="invite-finite-fields" hidden>
                <label for="invite-lifetime-value">Duration</label>
                <div style="display:flex;gap:8px;flex-wrap:wrap;align-items:center">
                  <input id="invite-lifetime-value" type="number" min="1" value="7" style="max-width:88px" />
                  <select id="invite-lifetime-unit" style="max-width:140px">
                    <option value="days">Days</option>
                    <option value="hours">Hours</option>
                    <option value="minutes">Minutes</option>
                  </select>
                </div>
              </div>
            </div>
            <div class="form-section guest-only" id="invite-guest-options">
              <h3>Location history</h3>
              <div class="checkbox-row">
                <input id="invite-share-location" type="checkbox" />
                <label for="invite-share-location">They may see where people on their map have been</label>
              </div>
            </div>
            <div class="invite-modal-actions">
              <button type="button" class="primary" id="invite-modal-primary">Make the invite</button>
              <button type="button" id="invite-modal-cancel">Cancel</button>
            </div>
            <div id="invite-results"></div>
          </div>
        </div>
      </div>
      <div id="dashboard-panel" class="main-panel" hidden>
        <p class="field-hint">The dashboard everyone starts with when they first sign in to the app. Each person can change their own afterwards. <a class="learn-more" href="https://docs.finest.rs/panel/dashboard" target="_blank" rel="noopener noreferrer">Learn more</a></p>
        <div class="toolbar">
          <button type="button" id="refresh-dashboard-template">Refresh</button>
          <input id="dashboard-template-search" type="search" placeholder="Search devices or entities" />
          <label for="dashboard-template-sort-mode">Sort by</label>
          <select id="dashboard-template-sort-mode">
            <option value="room">Room</option>
            <option value="device">Device type</option>
          </select>
          <span id="dashboard-template-loading" hidden>Loading…</span>
        </div>
        <div id="dashboard-template-root"></div>
        <div class="related-sticky-save" hidden>
          <span id="dashboard-template-saving" class="related-saving-label" hidden>Saving…</span>
          <button type="button" id="undo-dashboard-template" hidden>Undo</button>
          <button type="button" class="danger" id="clear-dashboard-template">Clear</button>
          <button type="button" class="primary" id="save-dashboard-template">Save</button>
        </div>
      </div>
      <div id="voice-panel" class="main-panel" hidden>
        <div class="form-section">
          <h3>Voice assistant in the app</h3>
          <div class="checkbox-row">
            <input id="voice-enabled" type="checkbox" />
            <label for="voice-enabled">Turn on the voice assistant in the app</label>
          </div>
          <p class="field-hint">
            People talk to the home from the app; Home Assistant's own voice assistant
            (Assist) understands them and answers. Off until you turn it on. <a class="learn-more" href="https://docs.finest.rs/panel/voice" target="_blank" rel="noopener noreferrer">Learn more</a>
          </p>
          <p class="field-hint">
            Owners and co-owners always see it. Residents and guests see it only when you tick
            Can use voice for them (People › Change access); new invites start without it.
          </p>
          <p class="field-hint">
            Assist acts as the person speaking. Someone limited to chosen devices can ask it
            anything, and it controls only the devices they're given.
            Home Assistant has no voice switch per person, so someone who signs in to Home
            Assistant itself can still reach Assist there.
          </p>
          <!-- Home Assistant Assist is the only assistant; the field stays for
               the stored setting and older apps. -->
          <select id="voice-provider" hidden>
            <option value="assist_pipeline">Home Assistant Assist</option>
          </select>
          <p id="voice-provider-status" class="status-line"></p>
          <div id="voice-pipelines-block">
            <h4>Which assistants the app may use</h4>
            <div id="voice-pipelines"></div>
            <p id="voice-pipelines-empty" class="field-hint" hidden>
              This Home Assistant has no voice assistant yet. Add one under Settings › Voice assistants.
            </p>
            <p class="field-hint">
              With more than one ticked, each person picks theirs in the app. With none ticked,
              voice does not run.
            </p>
          </div>
        </div>
        <div class="form-section" id="finest-voice-section" hidden>
          <h3>Finest voice <span class="h-link"><a class="learn-more" href="https://docs.finest.rs/panel/voice#finest-voice" target="_blank" rel="noopener noreferrer">Learn more</a></span></h3>
          <div id="finest-voice-status"></div>
          <div id="finest-voice-picker" hidden>
            <label for="finest-voice-select">Voice</label>
            <select id="finest-voice-select"></select>
            <p class="field-hint">
              The voice Finest speaks with unless a Home Assistant voice assistant picks another.
            </p>
          </div>
        </div>
        <div class="toolbar sticky-save">
          <button type="button" class="primary" id="voice-save">Save</button>
          <span id="voice-busy" hidden>Saving…</span>
        </div>
      </div>
    `;

    this._bindPanelSearch(root);
    root.getElementById("main-tab-installer")?.addEventListener("click", () =>
      this._setMainTab("installer")
    );
    root.getElementById("main-tab-settings").addEventListener("click", () =>
      this._setMainTab("settings")
    );
    root.getElementById("main-tab-relay").addEventListener("click", () =>
      this._setMainTab("relay")
    );
    root.getElementById("main-tab-push").addEventListener("click", () =>
      this._setMainTab("push")
    );
    root.getElementById("main-tab-backups").addEventListener("click", () =>
      this._setMainTab("backups")
    );
    root.getElementById("main-tab-people").addEventListener("click", () =>
      this._setMainTab("people")
    );
    root.getElementById("main-tab-related").addEventListener("click", () => {
      // Back to the page of Devices & names that was open last.
      const last = DEVICES_SUB_TABS.includes(this._devicesSubTab) ? this._devicesSubTab : "related";
      this._setMainTab(last);
    });
    for (const sub of DEVICES_SUB_TABS) {
      root.getElementById(`sub-tab-${sub}`)?.addEventListener("click", () => {
        this._setMainTab(sub);
      });
    }
    root.getElementById("main-tab-appliances").addEventListener("click", () => {
      this._setMainTab("appliances");
    });
    root.getElementById("access-setup")?.addEventListener("click", () => {
      void this._setupRemoteAccess();
    });
    this._bindCameraRelay(root);
    this._enhanceChipSelects(root);
    root.getElementById("main-tab-voice").addEventListener("click", () => {
      this._setMainTab("voice");
    });
    root.getElementById("voice-save")?.addEventListener("click", () => {
      void this._saveVoiceSettings();
    });
    root.getElementById("voice-pipelines")?.addEventListener("change", () => {
      this._voiceTouched = true;
      this._voicePipelinesTouched = true;
    });
    for (const id of ["voice-enabled", "voice-provider", "finest-voice-select"]) {
      root.getElementById(id)?.addEventListener("change", () => {
        this._voiceTouched = true;
        this._syncVoiceChrome();
      });
    }
    root.getElementById("refresh-webrtc-settings")?.addEventListener("click", () => {
      this._webrtcSettingsTouched = false;
      void this._loadWebRtcSettings(true);
    });
    root.getElementById("save-webrtc-settings")?.addEventListener("click", () => {
      void this._saveWebRtcSettings();
    });
    root.getElementById("restart-ha-webrtc")?.addEventListener("click", () => {
      void this._restartHomeAssistant("webrtc");
    });
    for (const id of [
      "webrtc-listening-ip",
      "webrtc-turn-username",
      "webrtc-turn-password",
      "webrtc-min-port",
      "webrtc-max-port",
      "webrtc-listen",
    ]) {
      root.getElementById(id)?.addEventListener("input", () => {
        this._webrtcSettingsTouched = true;
      });
      root.getElementById(id)?.addEventListener("change", () => {
        this._webrtcSettingsTouched = true;
      });
    }
    root.getElementById("refresh-nestfi-access")?.addEventListener("click", () => {
      void this._loadNestfiAccess(true);
    });
    root.getElementById("access-wan-ip")?.addEventListener("input", () => {
      this._accessWanIpTouched = true;
    });
    root.getElementById("access-include-debug-android-certs")?.addEventListener(
      "change",
      () => {
        if (this._accessSnapshot) this._accessAndroidCertsTouched = true;
        this._syncAccessAndroidCertsChrome();
      }
    );
    root.getElementById("access-android-sha256-certs")?.addEventListener(
      "input",
      () => {
        if (this._accessSnapshot) this._accessAndroidCertsTouched = true;
        this._syncAccessAndroidCertsChrome();
      }
    );
    root.getElementById("save-access-android-certs")?.addEventListener(
      "click",
      () => {
        void this._saveAccessAndroidCerts();
      }
    );
    root.getElementById("refetch-nestfi-access")?.addEventListener("click", () => {
      void this._refetchNestfiAccess();
    });
    root.getElementById("ensure-nestfi-addons")?.addEventListener("click", () => {
      void this._ensureNestfiAddons();
    });
    root.getElementById("start-nestfi-traefik")?.addEventListener("click", () => {
      void this._startNestfiAddon("traefik");
    });
    this._bindDevicesPanel(root);
    root.getElementById("refresh-dashboard").addEventListener("click", () =>
      this._loadDashboard()
    );
    root.getElementById("open-invite-modal")?.addEventListener("click", () =>
      void this._openInviteModal("invite")
    );
    root.getElementById("owner-required-go")?.addEventListener("click", () => {
      this._setMainTab("settings");
      root.getElementById("settings-owner-checkboxes")?.scrollIntoView({ block: "center" });
    });
    root.getElementById("close-invite-modal")?.addEventListener("click", () =>
      this._closeInviteModal()
    );
    root.getElementById("invite-modal-cancel")?.addEventListener("click", () =>
      this._closeInviteModal()
    );
    root.getElementById("invite-modal")?.addEventListener("click", (ev) => {
      if (ev.target?.id === "invite-modal") this._closeInviteModal();
    });
    root.getElementById("close-invite-qr")?.addEventListener("click", () => this._closeInviteQr());
    root.getElementById("invite-qr-modal")?.addEventListener("click", (ev) => {
      if (ev.target?.id === "invite-qr-modal") this._closeInviteQr();
    });
    root.addEventListener("keydown", (ev) => {
      if (ev.key === "Escape" && !root.getElementById("invite-qr-modal")?.hidden) this._closeInviteQr();
    });
    root.getElementById("invite-modal-primary")?.addEventListener("click", () =>
      this._onInviteModalPrimary()
    );
    root.getElementById("people-status-chips")?.addEventListener("click", (ev) => {
      const btn = ev.target.closest("button[data-status-filter]");
      if (!btn) return;
      this._peopleStatusFilter = btn.getAttribute("data-status-filter") || "all";
      this._renderPeopleView();
    });
    root.getElementById("refresh-dashboard-template").addEventListener("click", () =>
      this._loadDashboardTemplate(true)
    );
    root.getElementById("undo-dashboard-template")?.addEventListener("click", () => {
      this._undoDashboardTemplateEdit();
    });
    root.getElementById("dashboard-template-search")?.addEventListener("input", (e) => {
      this._dashboardTemplateSearch = String(e?.target?.value || "").trim().toLowerCase();
      this._renderDashboardTemplateView();
    });
    root.getElementById("dashboard-template-sort-mode")?.addEventListener("change", (e) => {
      const next = String(e?.target?.value || "").trim().toLowerCase();
      if (next !== "room" && next !== "device") return;
      if (next !== this._dashboardTemplatePreviewSortMode) {
        this._pushDashboardTemplateUndo();
        this._dashboardTemplatePreviewSortMode = next;
        // Part of the layout people get, not only of this preview.
        if (this._dashboardTemplateDraft) {
          this._dashboardTemplateDraft.dashboardSortMode = next;
          this._dashboardTemplateDirty = true;
          this._syncDashboardTemplateChrome();
        }
      }
      this._renderDashboardTemplateView();
    });
    root.getElementById("save-dashboard-template")?.addEventListener("click", () => {
      void this._saveDashboardTemplate();
    });
    root.getElementById("clear-dashboard-template")?.addEventListener("click", () => {
      void this._clearDashboardTemplate();
    });

    const persist = () => {
      const kindBefore = this._form.inviteKind || "guest";
      this._persistFormState();
      const kindAfter = this._form.inviteKind || "guest";
      if (kindAfter !== kindBefore && this._inviteModalMode !== "edit") {
        // "Local Access Only" follows the role until someone ticks it by hand:
        // on for guests, off for residents (owners and co-owners never).
        const localOnly = kindAfter === "guest";
        this._form.inviteLocalOnly = localOnly;
        const box = root.getElementById("invite-local-only");
        if (box) box.checked = localOnly;
        // "Everything" follows it the same way: residents start with every
        // device, guests start limited (owners and co-owners always all).
        const everything = kindAfter !== "guest";
        this._form.invitePermissionsAll = everything;
        const allBox = root.getElementById("invite-permissions-all");
        if (allBox) allBox.checked = everything;
      }
      this._syncInviteFormUi();
    };
    for (const id of [
      "invite-display-name",
      "invite-username",
      "invite-kind",
      "invite-local-only",
      "invite-share-all-residents",
      "invite-residents",
      "invite-permissions-all",
      "invite-domains",
      "invite-entities",
      "invite-areas",
      "invite-doors",
      "invite-indefinite",
      "invite-new-end",
      "invite-lifetime-unit",
      "invite-lifetime-value",
      "invite-share-location",
      "invite-voice",
    ]) {
      const el = root.getElementById(id);
      if (el) {
        el.addEventListener("input", persist);
        el.addEventListener("change", persist);
      }
    }
    root.getElementById("ha-changes")?.addEventListener("toggle", (ev) => {
      if (ev.target?.open) void this._loadHaChanges();
    });
    root.getElementById("ha-changes-refresh")?.addEventListener("click", () => {
      void this._loadHaChanges();
    });
    root.getElementById("finest-remote-enabled")?.addEventListener("change", (ev) => {
      void this._setFinestRemote(Boolean(ev.target?.checked));
    });
    root.getElementById("finest-remote-modes")?.addEventListener("change", (ev) => {
      const mode = ev.target?.value;
      if (mode) void this._setFinestRemoteMode(String(mode));
    });
    root.getElementById("finest-remote-refresh")?.addEventListener("click", () => {
      void this._checkFinestRemoteAgain();
    });
    root.getElementById("finest-remote-port-save")?.addEventListener("click", () => {
      void this._setFinestRemotePort();
    });
    root.getElementById("finest-remote-ha-url-action")?.addEventListener("click", () => {
      void this._setFinestRemoteHaUrl();
    });
    for (const id of ["ha-notices", "installer-notices"]) {
      root.getElementById(id)?.addEventListener("click", (ev) => {
        const btn = ev.target?.closest?.("button[data-notice-action]");
        if (!btn) return;
        const noticeId = btn.getAttribute("data-notice-id") || "";
        if (btn.getAttribute("data-notice-action") === "restart") {
          void this._restartHomeAssistant("notice");
        } else {
          void this._dismissHaNotice(noticeId);
        }
      });
    }
    root.getElementById("save-settings").addEventListener("click", () =>
      this._saveSettings()
    );
    root.getElementById("refresh-push-credentials")?.addEventListener("click", () => {
      void this._loadPushCredentials(true);
      void this._loadDashboard();
    });
    root.getElementById("save-stats-settings")?.addEventListener("click", () =>
      this._saveStatsSettings()
    );
    root.getElementById("test-stats-connection")?.addEventListener("click", () =>
      this._testStatsConnection()
    );
    // Password managers skip readonly fields; unlock only when the user focuses.
    root.getElementById("stats-home-token")?.addEventListener("focus", (ev) => {
      const el = ev.currentTarget;
      if (el instanceof HTMLInputElement) el.removeAttribute("readonly");
    });
    root.getElementById("install-integration-release")?.addEventListener("click", () =>
      void this._installIntegrationRelease()
    );
    root.getElementById("restart-banner-reload")?.addEventListener("click", () =>
      location.reload()
    );
    root.getElementById("restart-home-assistant")?.addEventListener("click", () =>
      void this._restartHomeAssistant("integration")
    );
    root.getElementById("restore-integration-rollback")?.addEventListener("click", () =>
      void this._restoreIntegrationRollback()
    );
    for (const id of [
      "stats-enabled",
      "stats-backend-url",
      "stats-home-token",
      "stats-report-interval",
    ]) {
      root.getElementById(id)?.addEventListener("input", () => {
        this._statsSettingsTouched = true;
        this._statsTestResult = null;
        this._syncStatsTestLine();
        this._syncStatsSettingsChrome();
      });
      root.getElementById(id)?.addEventListener("change", () => {
        this._statsSettingsTouched = true;
        this._statsTestResult = null;
        this._syncStatsTestLine();
        this._syncStatsSettingsChrome();
      });
    }
    root.getElementById("refresh-config-backups")?.addEventListener("click", () =>
      this._loadConfigBackups(true)
    );
    root.getElementById("save-config-backup-settings")?.addEventListener("click", () =>
      this._saveConfigBackupSettings()
    );
    for (const id of [
      "backup-settings-enabled",
      "backup-settings-cloud-upload",
      "backup-settings-max-count",
      "backup-settings-hour",
      "backup-settings-minute",
    ]) {
      const el = root.getElementById(id);
      if (!el) continue;
      const markTouched = () => {
        this._configBackupSettingsTouched = true;
        this._syncConfigBackupSettingsForm();
      };
      el.addEventListener("input", markTouched);
      el.addEventListener("change", markTouched);
    }
    root.getElementById("create-config-backup")?.addEventListener("click", () =>
      this._createManualConfigBackup()
    );
    root.getElementById("close-config-backup-modal")?.addEventListener("click", () =>
      this._closeConfigBackupModal()
    );
    root.getElementById("cancel-config-backup-restore")?.addEventListener("click", () =>
      this._closeConfigBackupModal()
    );
    root.getElementById("confirm-config-backup-restore")?.addEventListener("click", () =>
      this._restoreConfigBackupFromModal()
    );
    root.getElementById("config-backup-modal")?.addEventListener("click", (ev) => {
      if (ev.target?.id === "config-backup-modal") this._closeConfigBackupModal();
    });
    this._closeConfigBackupModal();
    root.getElementById("close-delete-slot-modal")?.addEventListener("click", () =>
      this._closeDeleteSlotModal()
    );
    root.getElementById("cancel-delete-slot")?.addEventListener("click", () =>
      this._closeDeleteSlotModal()
    );
    root.getElementById("delete-slot-modal")?.addEventListener("click", (ev) => {
      if (ev.target?.id === "delete-slot-modal") this._closeDeleteSlotModal();
    });
    root.getElementById("delete-slot-confirm")?.addEventListener("input", () =>
      this._syncDeleteSlotConfirmState()
    );
    root.getElementById("confirm-delete-slot")?.addEventListener("click", () =>
      this._deleteFinestSlotFromModal()
    );
    this._closeDeleteSlotModal();
    root
      .getElementById("settings-calendar-ha-entity")
      ?.addEventListener("change", () => this._syncCalendarEditingLock());
    for (const id of [
      "settings-home-label",
      "settings-resident-sharing",
      "settings-alarm-engine",
      "settings-calendar-ha-entity",
      "settings-calendar-ha-editing",
      "settings-lan-ssids",
    ]) {
      const el = root.getElementById(id);
      if (el) {
        // Before the first load the form is empty, and keeping an edit made
        // on it would save every other field as empty too.
        const touched = () => {
          if (this._dashboard?.integration) this._settingsTouched = true;
        };
        el.addEventListener("input", touched);
        el.addEventListener("change", touched);
      }
    }

    this._ensureDashboardTemplateDelegatedEvents();
    this._ensureOwnerRoleCheckboxEvents();
    this._restoreFormFields();
  }

  // --- Panel-wide settings search -------------------------------------------
  //
  // Indexes the live DOM (every panel is rendered, just hidden), so it always
  // matches what actually exists. Content a tab only renders after its first
  // data load (people cards, backup tables) joins the index once loaded.

  _bindPanelSearch(root) {
    const input = root.getElementById("panel-search");
    const results = root.getElementById("panel-search-results");
    if (!input || !results || this._panelSearchBound) return;
    this._panelSearchBound = true;
    let timer = null;
    input.addEventListener("input", () => {
      clearTimeout(timer);
      timer = setTimeout(() => this._runPanelSearch(), 140);
    });
    input.addEventListener("focus", () => this._runPanelSearch());
    input.addEventListener("keydown", (ev) => {
      if (ev.key === "Escape") {
        input.value = "";
        results.hidden = true;
      } else if (ev.key === "Enter") {
        results.querySelector(".panel-search-result")?.click();
      }
    });
    root.addEventListener("click", (ev) => {
      const path = ev.composedPath ? ev.composedPath() : [];
      if (!path.includes(input) && !path.includes(results)) {
        results.hidden = true;
      }
    });
  }

  _panelSearchIndex() {
    const root = this._root();
    const out = [];
    for (const tab of this._mainTabs()) {
      const panel = root?.getElementById(`${tab}-panel`);
      const tabLabel = (
        root?.getElementById(`main-tab-${tab}`)?.textContent || tab
      ).trim();
      // The tab itself is findable ("backups" -> go there).
      out.push({ tab, tabLabel, text: tabLabel, el: null });
      if (!panel) continue;
      const seen = new Set();
      const selector =
        "label, h2, h3, summary, .card-title, .sysauto-card-title, " +
        ".status-card-title, .mute-block-title";
      for (const el of panel.querySelectorAll(selector)) {
        const text = (el.textContent || "").replace(/\s+/g, " ").trim();
        if (!text || text.length < 2 || text.length > 90) continue;
        const key = text.toLowerCase();
        if (seen.has(key)) continue;
        seen.add(key);
        out.push({ tab, tabLabel, text, el });
      }
    }
    return out;
  }

  _runPanelSearch() {
    const root = this._root();
    const input = root?.getElementById("panel-search");
    const results = root?.getElementById("panel-search-results");
    if (!input || !results) return;
    const query = String(input.value || "").trim().toLowerCase();
    if (query.length < 2) {
      results.hidden = true;
      results.innerHTML = "";
      return;
    }
    const hits = this._panelSearchIndex()
      .filter((hit) => hit.text.toLowerCase().includes(query))
      .slice(0, 20);
    results.innerHTML = hits.length
      ? hits
          .map(
            (hit, index) => `
              <button type="button" class="panel-search-result"
                data-search-hit="${index}">
                <span class="psr-tab">${this._escapeHtml(hit.tabLabel)}</span>
                <span class="psr-label">${this._escapeHtml(hit.text)}</span>
              </button>
            `
          )
          .join("")
      : '<div class="panel-search-empty">Nothing matches.</div>';
    results.hidden = false;
    for (const btn of results.querySelectorAll("[data-search-hit]")) {
      btn.addEventListener("click", () => {
        const hit = hits[Number(btn.getAttribute("data-search-hit"))];
        if (hit) this._openPanelSearchHit(hit);
      });
    }
  }

  _openPanelSearchHit(hit) {
    const root = this._root();
    const results = root?.getElementById("panel-search-results");
    if (results) results.hidden = true;
    this._setMainTab(hit.tab);
    const el = hit.el;
    if (!el || !el.isConnected) return;
    requestAnimationFrame(() => {
      el.scrollIntoView({ block: "center", behavior: "smooth" });
      el.classList.add("search-hit");
      setTimeout(() => el.classList.remove("search-hit"), 1800);
    });
  }

  _setMainTab(tab, { updateRoute = true, replaceRoute = false } = {}) {
    if (!this._mainTabs().includes(tab)) tab = DEFAULT_MAIN_TAB;
    this._landedOnDefaultTab = false;
    this._mainTab = tab;
    if (updateRoute) this._writeRouteToLocation({ replace: replaceRoute });
    this._syncMainUi();
    this._renderActiveMainTab();
    this._primeMainTabData(tab);
  }

  _syncMainUi() {
    const root = this._root();
    if (!root) return;
    const tabs = this._mainTabs();
    const inDevices = DEVICES_SUB_TABS.includes(this._mainTab);
    if (inDevices) this._devicesSubTab = this._mainTab;
    for (const t of tabs) {
      const btn = root.getElementById(`main-tab-${t}`);
      const panel = root.getElementById(`${t}-panel`);
      const on = this._mainTab === t || (t === "related" && inDevices);
      if (btn) btn.classList.toggle("active", on);
      if (panel) panel.hidden = this._mainTab !== t;
    }
    const subTabs = root.getElementById("devices-sub-tabs");
    if (subTabs) subTabs.hidden = !inDevices;
    for (const sub of DEVICES_SUB_TABS) {
      root.getElementById(`sub-tab-${sub}`)?.classList.toggle("active", this._mainTab === sub);
    }
    this._renderHomeHead();
    this._syncError();
    this._syncRestartBanner();
    this._syncOwnerRequiredBanner();
    if (this._mainTab === "related") this._syncRelatedVisibilityChrome();
    if (this._mainTab === "dashboard") this._syncDashboardTemplateChrome();
    if (this._mainTab === "people") {
      // Form chrome only — do not rebuild invite QR/results here. HA pushes a
      // new `hass` object every few seconds; rewriting those nodes clears text
      // selection and focus in the invite modal.
      this._syncInviteFormUi();
    }
    const saveBtn = root.getElementById("save-settings");
    if (saveBtn) {
      saveBtn.disabled = this._settingsSaving || this._busy || !this._dashboard?.integration;
    }
  }

  _renderActiveMainTab() {
    if (!this._root()) return;
    this._applyInstallMode();
    switch (this._mainTab) {
      case "settings":
        if (!this._settingsTouched) this._syncSettingsForm();
        else this._renderOwnerRoleCheckboxes();
        break;
      case "relay":
      case "installer":
        if (!this._statsSettingsTouched) this._syncStatsSettingsForm();
        this._syncStatsSettingsChrome();
        this._syncIntegrationUpdatesChrome();
        this._syncNestfiAccessChrome();
        this._renderNestfiAddonStatus();
        this._renderAccessStatusView();
        this._renderAccessSteps();
        this._renderCameraRelay();
        if (!this._isOwnHome()) {
          if (!this._webrtcSettingsTouched) this._syncWebRtcSettingsForm();
          this._syncWebRtcSettingsChrome();
        }
        break;
      case "push":
        this._syncPushCredentialsStatus();
        this._syncPushCredentialsChrome();
        this._renderPushAdminView();
        break;
      case "backups":
        this._syncConfigBackupSettingsForm();
        this._renderConfigBackups();
        break;
      case "people":
        this._renderPeopleView();
        this._syncPeopleQrResult();
        break;
      case "dashboard":
        this._syncDashboardTemplateChrome();
        if (!this._dashboardTemplateDraft && !this._dashboardTemplateLoading) {
          void this._loadDashboardTemplate(false);
        } else if (!this._dashboardTemplateSources && !this._dashboardTemplateLoading) {
          void this._loadDashboardTemplateSources();
        }
        this._renderDashboardTemplateView();
        break;
      case "related":
        if (!this._relatedManualEntitiesTouched) this._syncRelatedManualEntitiesForm();
        this._scheduleRelatedVisibilityRender(true);
        break;
      case "appliances":
        this._renderSysAutoView();
        break;
      case "voice":
        if (!this._voiceTouched) this._syncVoiceForm();
        this._syncVoiceChrome();
        break;
    }
  }

  _syncError() {
    const root = this._root();
    const errorArea = root?.getElementById("error-area");
    if (!errorArea) return;
    if (this._error) {
      errorArea.hidden = false;
      errorArea.className = "error";
      errorArea.textContent = this._error;
    } else {
      errorArea.hidden = true;
      errorArea.textContent = "";
    }
  }

  async _loadDashboard() {
    if (!this._hass || this._dashboardLoading) return;
    this._dashboardLoading = true;
    const root = this._root();
    const loading = root?.getElementById("dashboard-loading");
    if (loading) loading.hidden = false;
    try {
      const res = await this._call("finest_app/list_people_admin_dashboard", {
        username: this._username(),
      });
      this._dashboard = res || null;
      this._renderHomeHead();
      this._error = "";
    } catch (e) {
      this._error = String(e?.message || e);
    } finally {
      this._dashboardLoading = false;
      if (loading) loading.hidden = true;
      this._syncMainUi();
      if (!this._settingsTouched) this._syncSettingsForm();
      else this._renderOwnerRoleCheckboxes();
      if (!this._relatedManualEntitiesTouched) this._syncRelatedManualEntitiesForm();
      this._renderActiveMainTab();
      if (this._mainTab === "people") {
        this._fillResidentPicker();
        void this._loadSlots();
      }
    }
  }

  _formatBackupWhen(iso) {
    const raw = String(iso || "").trim();
    if (!raw) return "Unknown time";
    const dt = new Date(raw);
    if (Number.isNaN(dt.getTime())) return raw.replace("T", " ");
    return dt.toLocaleString(undefined, {
      month: "short",
      day: "numeric",
      year: "numeric",
      hour: "numeric",
      minute: "2-digit",
    });
  }

  _escapeHtml(value) {
    return String(value ?? "")
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;")
      .replace(/'/g, "&#39;");
  }

  _scopeLabel(scopeId) {
    const row = (this._configBackupScopes || []).find((s) => s.id === scopeId);
    return row?.label || scopeId || "full";
  }

  async _loadConfigBackups(force = false) {
    if (!this._hass || this._configBackupsLoading) return;
    if (!force && this._configBackups.length > 0 && this._configBackupSettingsLoaded) return;
    this._configBackupsLoading = true;
    const savesBefore = this._configBackupSaves || 0;
    const root = this._root();
    const loading = root?.getElementById("config-backups-loading");
    if (loading) loading.hidden = false;
    try {
      const res = await this._call("finest_app/list_config_backups");
      this._configBackups = Array.isArray(res?.backups) ? res.backups : [];
      this._configBackupScopes = Array.isArray(res?.scopes) ? res.scopes : [];
      // Read before a save that has finished since: the save's answer is newer.
      const stale = savesBefore !== (this._configBackupSaves || 0);
      if (!stale && res?.settings && typeof res.settings === "object") {
        this._configBackupSettings = {
          enabled: Boolean(res.settings.enabled),
          max_automated_backups: Number(res.settings.max_automated_backups) || 7,
          schedule_hour: Number(res.settings.schedule_hour) || 0,
          schedule_minute: Number(res.settings.schedule_minute) || 0,
          cloud_upload_enabled: Boolean(res.settings.cloud_upload_enabled),
        };
        this._configBackupSettingsLoaded = true;
      }
      void this._loadConfigBackupCloudPolicy();
      if (this._mainTab === "backups") {
        this._syncConfigBackupSettingsForm();
        this._renderConfigBackups();
      }
    } catch (e) {
      this._error = String(e?.message || e);
      this._syncError();
    } finally {
      this._configBackupsLoading = false;
      if (loading) loading.hidden = true;
      if (this._mainTab === "backups") this._renderConfigBackups();
    }
  }

  async _loadConfigBackupCloudPolicy() {
    try {
      const policy = (await this._call("finest_app/get_config_backup_cloud_policy"))
        ?.cloud_policy;
      if (!policy || typeof policy !== "object") return;
      this._configBackupCloudPolicy = {
        stats_configured: Boolean(policy.stats_configured),
        upload_allowed:
          policy.upload_allowed == null ? null : Boolean(policy.upload_allowed),
        ok: Boolean(policy.ok),
      };
      if (this._mainTab === "backups") this._syncConfigBackupSettingsForm();
    } catch (_e) {
      // Only the hint about the cloud copy needs it.
    }
  }

  _syncConfigBackupSettingsForm() {
    const root = this._root();
    if (!root || !this._configBackupSettings) return;
    const s = this._configBackupSettings;
    const policy = this._configBackupCloudPolicy || {};
    const enabled = root.getElementById("backup-settings-enabled");
    const cloudUpload = root.getElementById("backup-settings-cloud-upload");
    const maxCount = root.getElementById("backup-settings-max-count");
    const hour = root.getElementById("backup-settings-hour");
    const minute = root.getElementById("backup-settings-minute");
    const saving = root.getElementById("config-backup-settings-saving");
    const saveBtn = root.getElementById("save-config-backup-settings");
    const hint = root.getElementById("backup-cloud-upload-hint");
    const blocked = root.getElementById("backup-cloud-upload-blocked");
    // Preserve in-progress edits — dashboard/backup reloads call this often.
    if (!this._configBackupSettingsTouched) {
      if (enabled) enabled.checked = Boolean(s.enabled);
      if (cloudUpload) cloudUpload.checked = Boolean(s.cloud_upload_enabled);
      if (maxCount) maxCount.value = String(s.max_automated_backups ?? 7);
      if (hour) hour.value = String(s.schedule_hour ?? 1);
      if (minute) minute.value = String(s.schedule_minute ?? 0);
    }
    if (cloudUpload) cloudUpload.disabled = !policy.stats_configured;
    if (saving) saving.hidden = !this._configBackupSettingsSaving;
    // Until the home has answered, the form shows defaults. Saving those
    // switched the cloud copy off.
    const loaded = Boolean(this._configBackupSettingsLoaded);
    for (const el of [enabled, maxCount, hour, minute]) if (el) el.disabled = !loaded;
    if (cloudUpload && !loaded) cloudUpload.disabled = true;
    if (saveBtn) saveBtn.disabled = this._configBackupSettingsSaving || !loaded;
    if (hint) {
      hint.textContent = "So the home can be restored even if this machine fails.";
    }
    if (blocked) {
      const cloudOn = this._configBackupSettingsTouched
        ? Boolean(cloudUpload?.checked)
        : Boolean(s.cloud_upload_enabled);
      const showBlocked =
        cloudOn && policy.ok && policy.upload_allowed === false;
      blocked.hidden = !showBlocked;
    }
  }

  async _saveConfigBackupSettings() {
    if (!this._hass || this._configBackupSettingsSaving || !this._configBackupSettingsLoaded) return;
    const root = this._root();
    const enabled = root?.getElementById("backup-settings-enabled");
    const cloudUpload = root?.getElementById("backup-settings-cloud-upload");
    const maxCount = root?.getElementById("backup-settings-max-count");
    const hour = root?.getElementById("backup-settings-hour");
    const minute = root?.getElementById("backup-settings-minute");
    // Read the live form before any sync; cache/sync used to wipe the toggle.
    const payload = {
      enabled: Boolean(enabled?.checked),
      cloud_upload_enabled: Boolean(cloudUpload?.checked),
      max_automated_backups: Number(maxCount?.value || 7),
      schedule_hour: Number(hour?.value || 0),
      schedule_minute: Number(minute?.value || 0),
    };
    this._configBackupSettings = { ...this._configBackupSettings, ...payload };
    this._configBackupSettingsSaving = true;
    this._syncConfigBackupSettingsForm();
    try {
      const res = await this._call(
        "finest_app/save_config_backup_settings",
        payload,
      );
      this._configBackupSaves = (this._configBackupSaves || 0) + 1;
      if (res?.settings && typeof res.settings === "object") {
        this._configBackupSettings = {
          enabled: Boolean(res.settings.enabled),
          max_automated_backups: Number(res.settings.max_automated_backups) || 7,
          schedule_hour: Number(res.settings.schedule_hour) || 0,
          schedule_minute: Number(res.settings.schedule_minute) || 0,
          cloud_upload_enabled: Boolean(res.settings.cloud_upload_enabled),
        };
      }
      this._configBackupSettingsTouched = false;
      this._error = "";
      await this._loadConfigBackups(true);
    } catch (e) {
      this._error = String(e?.message || e);
      this._syncError();
    } finally {
      this._configBackupSettingsSaving = false;
      this._syncConfigBackupSettingsForm();
    }
  }

  async _createManualConfigBackup() {
    if (!this._hass || this._configBackupManualBusy) return;
    const root = this._root();
    const busy = root?.getElementById("config-backup-manual-busy");
    const btn = root?.getElementById("create-config-backup");
    this._configBackupManualBusy = true;
    if (busy) busy.hidden = false;
    if (btn) btn.disabled = true;
    try {
      await this._call("finest_app/create_config_backup");
      this._error = "";
      await this._loadConfigBackups(true);
    } catch (e) {
      this._error = String(e?.message || e);
      this._syncError();
    } finally {
      this._configBackupManualBusy = false;
      if (busy) busy.hidden = true;
      if (btn) btn.disabled = false;
    }
  }

  async _deleteManualConfigBackup(backupId) {
    if (!this._hass || !backupId) return;
    if (
      !confirm(
        `Delete manual backup ${backupId}? This cannot be undone.`
      )
    ) {
      return;
    }
    try {
      await this._call("finest_app/delete_config_backup", { backup_id: backupId });
      this._error = "";
      await this._loadConfigBackups(true);
    } catch (e) {
      this._error = String(e?.message || e);
      this._syncError();
    }
  }

  // --- Appliance cycle (system automations) --------------------------------
  //
  // Finest owns the automation body; this tab only collects what the home has
  // to supply. The form is drawn from the schema `list_system_automations`
  // sends rather than from field names hard-coded here, so a definition added
  // to a later integration is configurable without touching this file.

  async _loadSystemAutomations() {
    this._sysAutoLoading = true;
    this._renderSysAutoView();
    try {
      const res = await this._call("finest_app/list_system_automations");
      this._sysAutoDefs = Array.isArray(res?.definitions) ? res.definitions : [];
      this._sysAutoRows = Array.isArray(res?.automations) ? res.automations : [];
      this._sysAutoLoaded = true;
      this._error = "";
    } catch (e) {
      this._error = String(e?.message || e);
    } finally {
      this._sysAutoLoading = false;
      this._renderSysAutoView();
      this._syncError();
    }
  }

  _definitionById(definitionId) {
    return this._sysAutoDefs.find((d) => d?.id === definitionId) || null;
  }

  /// The definition the open draft belongs to.
  _draftDefinition() {
    return this._definitionById(this._sysAutoDraftDefinitionId);
  }

  /// Sensible starting values for a new instance, read off the schema rather
  /// than hard-coded -- a definition added later gets a usable form for free.
  _draftDefaults(definition) {
    const draft = {};
    for (const field of definition?.settings_schema || []) {
      const key = String(field?.key || "");
      if (!key) continue;
      let value;
      switch (String(field.kind)) {
        case "section": continue;
        case "bool": value = field.default !== false; break;
        case "int": case "float": value = Number(field.minimum ?? 0); break;
        case "choice": value = String(field.choices?.[0]?.value ?? ""); break;
        case "weekdays": value = []; break;
        case "accounts": value = []; break;
        case "entities": value = []; break;
        case "time": value = key.endsWith("_end") ? "17:00:00" : "09:00:00"; break;
        default: value = "";
      }
      this._setPath(draft, key, value);
    }
    return draft;
  }

  // Schema keys address a nested instance ("settings.stop_watts"), so the form
  // can expose the calibration numbers without knowing they live in a
  // sub-object.
  _getPath(instance, key) {
    let node = instance;
    for (const segment of String(key).split(".")) {
      if (node == null || typeof node !== "object") return undefined;
      node = node[segment];
    }
    return node;
  }

  _setPath(instance, key, value) {
    const segments = String(key).split(".");
    let node = instance;
    for (const segment of segments.slice(0, -1)) {
      if (node[segment] == null || typeof node[segment] !== "object") {
        node[segment] = {};
      }
      node = node[segment];
    }
    node[segments[segments.length - 1]] = value;
  }

  _schemaFields(definition, group) {
    const fields = Array.isArray(definition?.settings_schema)
      ? definition.settings_schema
      : [];
    return fields.filter((f) => {
      // Fall back to the old boolean so a field from an integration that
      // predates grouping still lands somewhere.
      const own = String(f?.group ?? (f?.advanced ? "advanced" : ""));
      return own === group;
    });
  }

  /// Household usernames, for a FIELD_ACCOUNTS picker.
  ///
  /// Drawn from the same People-tab payload the panel already loads: owners,
  /// co-owners and anyone invited. Guests are included -- whether a guest
  /// should hear the washing machine is the installer's call to make, not a
  /// filter to hard-code here.
  _sysAutoAccountChoices() {
    const dashboard = this._dashboard || {};
    const rows = [
      ...(dashboard.owners || []),
      ...(dashboard.co_owners || []),
      ...(dashboard.invitations || []),
    ];
    const out = [];
    const seen = new Set();
    for (const person of rows) {
      const username = String(person?.username || "").trim();
      if (!username || seen.has(username)) continue;
      seen.add(username);
      out.push({
        value: username,
        label: String(person?.display_name || username),
      });
    }
    out.sort((a, b) => a.label.localeCompare(b.label));
    return out;
  }

  _startSysAutoDraft(definitionId, slug) {
    const definition = this._definitionById(definitionId);
    if (!definition) return;
    this._sysAutoDraftDefinitionId = definitionId;
    if (slug) {
      const row = this._sysAutoRows.find(
        (r) => r?.slug === slug && r?.definition_id === definitionId
      );
      if (!row) return;
      this._sysAutoDraft = JSON.parse(JSON.stringify(row.instance || {}));
      // What the editor started from: the integration saves the difference, so
      // what the household changed in the app meanwhile stays.
      this._sysAutoDraftBase = JSON.parse(JSON.stringify(row.instance || {}));
      this._sysAutoDraftSlug = slug;
    } else {
      this._sysAutoDraft = this._draftDefaults(definition);
      // An appliance starts from its type's preset; other definitions carry
      // their own defaults in the schema and need nothing here.
      const presets = definition.appliance_presets || {};
      const type = String(this._sysAutoDraft.appliance_type || "");
      if (presets[type]) this._sysAutoDraft.settings = { ...presets[type] };
      this._sysAutoDraftSlug = null;
    }
    this._sysAutoAdvancedOpen = false;
    this._applianceCalibrationNote = "";
    this._sysAutoScrollToEditor = true;
    this._renderSysAutoView();
  }

  _cancelSysAutoDraft() {
    this._sysAutoDraft = null;
    this._sysAutoDraftSlug = null;
    this._applianceCalibrationNote = "";
    this._renderSysAutoView();
  }

  _sysAutoDraftComplete() {
    const draft = this._sysAutoDraft;
    if (!draft) return false;
    const definition = this._draftDefinition();
    const fields = Array.isArray(definition?.settings_schema)
      ? definition.settings_schema
      : [];
    for (const field of fields) {
      if (!field?.required) continue;
      const value = this._getPath(draft, field.key);
      // A required list (lights to blink) is complete once it has one entry.
      const empty = Array.isArray(value)
        ? value.length === 0
        : value === undefined || value === null || String(value).trim() === "";
      if (empty) return false;
    }
    return true;
  }

  async _saveSysAutoDraft() {
    if (!this._sysAutoDraft || this._sysAutoBusy) return;
    this._sysAutoBusy = true;
    this._renderSysAutoView();
    try {
      // The slug is derived from the name server-side, so renaming an existing
      // appliance would otherwise create a second one. Pin the original.
      const instance = { ...this._sysAutoDraft };
      if (this._sysAutoDraftSlug) instance.slug = this._sysAutoDraftSlug;
      await this._call("finest_app/upsert_system_automation", {
        definition_id: this._sysAutoDraftDefinitionId,
        instance,
        ...(this._sysAutoDraftSlug
          ? { base: this._sysAutoDraftBase || {} }
          : { create: true }),
      });
      this._sysAutoDraft = null;
      this._sysAutoDraftSlug = null;
      this._error = "";
      await this._loadSystemAutomations();
    } catch (e) {
      this._error = String(e?.message || e);
      this._syncError();
    } finally {
      this._sysAutoBusy = false;
      this._renderSysAutoView();
    }
  }

  async _setSysAutoEnabled(definitionId, slug, enabled) {
    if (this._sysAutoBusy) return;
    this._sysAutoBusy = true;
    this._renderSysAutoView();
    try {
      await this._call("finest_app/set_system_automation_enabled", {
        definition_id: definitionId,
        slug,
        enabled,
      });
      this._error = "";
      await this._loadSystemAutomations();
    } catch (e) {
      this._error = String(e?.message || e);
      this._syncError();
    } finally {
      this._sysAutoBusy = false;
      this._renderSysAutoView();
    }
  }

  async _deleteSysAuto(definitionId, slug) {
    if (this._sysAutoBusy) return;
    const ok = globalThis.confirm?.(
      `Remove "${slug}"? This deletes the automation and its sensor. ` +
        "To keep them, turn it off instead."
    );
    if (!ok) return;
    this._sysAutoBusy = true;
    this._renderSysAutoView();
    try {
      await this._call("finest_app/delete_system_automation", {
        definition_id: definitionId,
        slug,
      });
      if (this._sysAutoDraftSlug === slug) {
        this._sysAutoDraft = null;
        this._sysAutoDraftSlug = null;
      }
      this._error = "";
      await this._loadSystemAutomations();
    } catch (e) {
      this._error = String(e?.message || e);
      this._syncError();
    } finally {
      this._sysAutoBusy = false;
      this._renderSysAutoView();
    }
  }

  async _calibrateAppliance() {
    const draft = this._sysAutoDraft;
    const powerEntityId = String(draft?.power_entity_id || "");
    if (!powerEntityId || this._applianceCalibrating) return;
    this._applianceCalibrating = true;
    this._applianceCalibrationNote = "Reading the plug's history…";
    this._renderSysAutoView();
    try {
      const res = await this._call("finest_app/calibrate_appliance_power", {
        power_entity_id: powerEntityId,
        appliance_type: String(draft.appliance_type || ""),
      });
      if (!res?.suggestion) {
        // Not a failure: a plug that has never seen a cycle has nothing to
        // learn from, and the appliance defaults still stand.
        this._applianceCalibrationNote =
          res?.reason === "no_cycle_observed"
            ? "No cycle in the recorded history yet. Run one, then try again."
            : "Not enough history yet. Run one cycle, then try again.";
      } else {
        const settings = { ...(draft.settings || {}) };
        for (const [key, value] of Object.entries(res.suggestion)) {
          if (key.startsWith("observed_") || key === "sample_count") continue;
          settings[key] = value;
        }
        draft.settings = settings;
        this._sysAutoAdvancedOpen = true;
        const idle = res.suggestion.observed_idle_watts;
        const running = res.suggestion.observed_running_watts;
        this._applianceCalibrationNote =
          idle != null && running != null
            ? `Idle around ${idle} W, running around ${running} W ` +
              `(${res.sample_count} readings).`
            : "Thresholds updated.";
      }
      this._error = "";
    } catch (e) {
      this._applianceCalibrationNote = "Could not read the plug's history.";
      this._error = String(e?.message || e);
      this._syncError();
    } finally {
      this._applianceCalibrating = false;
      this._renderSysAutoView();
    }
  }

  /// Entity ids matching a schema field's domain / device_class filter.
  _sysAutoEntityChoices(field) {
    // A doorbell unlocks through a lock *or* a script, so the filter is a list.
    const domains = Array.isArray(field?.domains) && field.domains.length
      ? field.domains.map(String)
      : String(field?.domain || "") ? [String(field.domain)] : [];
    const deviceClass = String(field?.device_class || "");
    const out = [];
    for (const [entityId, state] of Object.entries(this._hass?.states || {})) {
      if (domains.length && !domains.some((d) => entityId.startsWith(`${d}.`))) {
        continue;
      }
      if (deviceClass && state?.attributes?.device_class !== deviceClass) continue;
      out.push({
        value: entityId,
        label: String(state?.attributes?.friendly_name || entityId),
      });
    }
    out.sort((a, b) => a.label.localeCompare(b.label));
    return out;
  }

  _renderSysAutoField(field, draft) {
    const key = String(field.key);
    const id = `appliance-field-${key.replace(/[^a-z0-9]+/gi, "-")}`;
    const label = this._escapeHtml(String(field.label || key));
    const help = field.help
      ? `<p class="field-hint">${this._escapeHtml(String(field.help))}</p>`
      : "";
    const value = this._getPath(draft, key);
    const kind = String(field.kind || "");

    // A heading over the fields that follow; it holds no value.
    if (kind === "section") {
      return `<h4>${label}</h4>${help}`;
    }

    if (kind === "bool") {
      return `
        <div class="checkbox-row">
          <input id="${id}" type="checkbox" data-appliance-key="${this._escapeHtml(key)}"
            data-appliance-kind="bool" ${value ? "checked" : ""} />
          <label for="${id}">${label}</label>
        </div>
        ${help}
      `;
    }

    if (kind === "weekdays") {
      const chosen = new Set(
        (Array.isArray(value) ? value : []).map((day) => Number(day))
      );
      const names = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"];
      const toggles = names
        .map(
          (label, index) => `
            <label class="weekday-toggle">
              <input type="checkbox" data-appliance-weekday="${this._escapeHtml(key)}"
                data-weekday-index="${index}" ${chosen.has(index) ? "checked" : ""} />
              ${this._escapeHtml(label)}
            </label>
          `
        )
        .join("");
      return `<label>${label}</label><div class="weekday-row">${toggles}</div>${help}`;
    }

    if (kind === "time") {
      // "HH:MM:SS" on the wire; <input type=time> speaks "HH:MM".
      const stored = String(value ?? "");
      return `
        <label for="${id}">${label}</label>
        <input id="${id}" type="time" step="60"
          data-appliance-key="${this._escapeHtml(key)}"
          data-appliance-kind="time"
          value="${this._escapeHtml(stored.slice(0, 5))}" />
        ${help}
      `;
    }

    if (kind === "accounts") {
      const chosen = new Set(Array.isArray(value) ? value.map(String) : []);
      const people = this._sysAutoAccountChoices();
      const boxes = people.length
        ? people
            .map(
              (person, index) => `
                <div class="checkbox-row">
                  <input id="${id}-${index}" type="checkbox"
                    data-appliance-account="${this._escapeHtml(key)}"
                    data-appliance-username="${this._escapeHtml(person.value)}"
                    ${chosen.has(person.value) ? "checked" : ""} />
                  <label for="${id}-${index}">${this._escapeHtml(person.label)}</label>
                </div>
              `
            )
            .join("")
        : '<p class="field-hint">No household accounts yet.</p>';
      return `<label>${label}</label>${boxes}${help}`;
    }

    if (kind === "entities") {
      // Same shape as accounts: one checkbox per candidate, filtered the way a
      // single entity field is. An entity that has gone missing is still
      // drawn, or saving the form would silently drop it.
      const chosen = Array.isArray(value) ? value.map(String) : [];
      const choices = this._sysAutoEntityChoices(field);
      const known = new Set(choices.map((c) => c.value));
      const rows = [
        ...choices,
        ...chosen
          .filter((e) => !known.has(e))
          .map((e) => ({ value: e, label: `${e} (unavailable)` })),
      ];
      const chosenSet = new Set(chosen);
      const boxes = rows.length
        ? rows
            .map(
              (choice, index) => `
                <div class="checkbox-row">
                  <input id="${id}-${index}" type="checkbox"
                    data-appliance-entities="${this._escapeHtml(key)}"
                    data-appliance-entity-id="${this._escapeHtml(choice.value)}"
                    ${chosenSet.has(choice.value) ? "checked" : ""} />
                  <label for="${id}-${index}">${this._escapeHtml(choice.label)}</label>
                </div>
              `
            )
            .join("")
        : '<p class="field-hint">No matching entities in this home.</p>';
      return `<label>${label}</label>${boxes}${help}`;
    }

    let control;
    if (kind === "choice" || kind === "entity") {
      const choices =
        kind === "entity"
          ? this._sysAutoEntityChoices(field)
          : (field.choices || []).map((c) => ({
              value: String(c.value),
              label: String(c.label ?? c.value),
            }));
      const current = String(value ?? "");
      const blank = field.required
        ? '<option value="">Choose…</option>'
        : '<option value="">None</option>';
      // An entity that has gone missing still has to be visible, or saving the
      // form would silently drop it.
      const known = choices.some((c) => c.value === current);
      const orphan =
        current && !known
          ? `<option value="${this._escapeHtml(current)}" selected>${this._escapeHtml(current)} (unavailable)</option>`
          : "";
      const options = choices
        .map(
          (c) =>
            `<option value="${this._escapeHtml(c.value)}" ${
              c.value === current ? "selected" : ""
            }>${this._escapeHtml(c.label)}</option>`
        )
        .join("");
      control = `
        <select id="${id}" data-appliance-key="${this._escapeHtml(key)}"
          data-appliance-kind="${this._escapeHtml(kind)}">
          ${current ? "" : blank}${orphan}${options}
        </select>
      `;
    } else if (kind === "int" || kind === "float") {
      const step = field.step != null ? ` step="${Number(field.step)}"` : "";
      const min = field.minimum != null ? ` min="${Number(field.minimum)}"` : "";
      const max = field.maximum != null ? ` max="${Number(field.maximum)}"` : "";
      const unit = field.unit
        ? ` <span class="field-unit">${this._escapeHtml(String(field.unit))}</span>`
        : "";
      control = `
        <input id="${id}" type="number"${step}${min}${max}
          data-appliance-key="${this._escapeHtml(key)}"
          data-appliance-kind="${this._escapeHtml(kind)}"
          value="${this._escapeHtml(String(value ?? ""))}" />${unit}
      `;
    } else {
      control = `
        <input id="${id}" type="text" maxlength="200"
          data-appliance-key="${this._escapeHtml(key)}"
          data-appliance-kind="text"
          placeholder="${this._escapeHtml(this._sysAutoFieldPlaceholder(key, draft))}"
          value="${this._escapeHtml(String(value ?? ""))}" />
      `;
    }

    const required = field.required ? ' <span class="required-mark">*</span>' : "";
    return `<label for="${id}">${label}${required}</label>${control}${help}`;
  }

  /// What a blank message template falls back to, so an installer can see the
  /// built-in copy instead of guessing at it.
  _sysAutoFieldPlaceholder(key, draft) {
    const parts = String(key).split(".");
    if (parts.length !== 3 || parts[0] !== "message_templates") return "";
    const [, language, kind] = parts;
    const defaults = this._draftDefinition()?.default_messages || {};
    const applianceType = String(draft?.appliance_type || "generic");
    return String(defaults?.[language]?.[applianceType]?.[kind] || "");
  }

  async _resetSysAutoMessages() {
    const slug = this._sysAutoDraftSlug;
    if (!slug || this._sysAutoBusy) return;
    this._sysAutoBusy = true;
    this._renderSysAutoView();
    try {
      await this._call("finest_app/reset_system_automation_notification_text", {
        definition_id: this._sysAutoDraftDefinitionId,
        slug,
      });
      this._error = "";
    } catch (e) {
      this._error = String(e?.message || e);
      this._syncError();
    } finally {
      this._sysAutoBusy = false;
      this._renderSysAutoView();
    }
  }

  /** Open the editor where it was asked for: under the automation being
   * edited, or at the top of its card for "+ Add" — not below every card. */
  _placeSysAutoEditor(box, definitionId) {
    const root = this._root();
    const card = Array.from(root?.querySelectorAll(".sysauto-card[data-definition-id]") || []).find(
      (el) => el.getAttribute("data-definition-id") === String(definitionId)
    );
    if (!card) return;
    let target = null;
    const slug = this._sysAutoDraftSlug;
    const row = slug
      ? Array.from(card.querySelectorAll("tr[data-slug]")).find(
          (tr) => tr.getAttribute("data-slug") === String(slug)
        )
      : null;
    if (row) {
      let editorRow = row.nextElementSibling;
      if (!editorRow?.classList.contains("sysauto-editor-row")) {
        editorRow = document.createElement("tr");
        editorRow.className = "sysauto-editor-row";
        const cell = document.createElement("td");
        cell.colSpan = row.children.length || 4;
        editorRow.appendChild(cell);
        row.after(editorRow);
      }
      target = editorRow.firstElementChild;
    } else {
      target = card;
    }
    // Only move when it is not already there: moving drops focus mid-typing.
    if (box.parentElement !== target) {
      if (target === card) card.querySelector(".sysauto-card-head")?.after(box);
      else target.appendChild(box);
    }
    if (this._sysAutoScrollToEditor) {
      this._sysAutoScrollToEditor = false;
      requestAnimationFrame(() => box.scrollIntoView({ behavior: "smooth", block: "nearest" }));
    }
  }

  _renderSysAutoEditor() {
    const root = this._root();
    const box = root?.getElementById("appliance-editor");
    if (!box) return;
    const draft = this._sysAutoDraft;
    const definition = this._draftDefinition();
    if (!draft || !definition) {
      box.hidden = true;
      box.innerHTML = "";
      return;
    }
    box.hidden = false;
    this._placeSysAutoEditor(box, definition.id);

    const basic = this._schemaFields(definition, "")
      .map((f) => this._renderSysAutoField(f, draft))
      .join("");
    const messages = this._schemaFields(definition, "messages")
      .map((f) => this._renderSysAutoField(f, draft))
      .join("");
    const advanced = this._schemaFields(definition, "advanced")
      .map((f) => this._renderSysAutoField(f, draft))
      .join("");
    const note = this._applianceCalibrationNote
      ? `<p class="field-hint">${this._escapeHtml(this._applianceCalibrationNote)}</p>`
      : "";
    // Calibration reads a metering plug's history; a doorbell has none.
    const supportsCalibration = Boolean(definition.appliance_presets);
    const canCalibrate =
      supportsCalibration &&
      Boolean(draft.power_entity_id) &&
      !this._applianceCalibrating;

    box.innerHTML = `
      <div class="form-section">
        <h3>${this._sysAutoDraftSlug ? "Edit" : "New"} ${this._escapeHtml(
          definition.title || "appliance"
        )}</h3>
        ${basic}
        ${
          messages
            ? `
        <details id="appliance-messages" ${this._sysAutoMessagesOpen ? "open" : ""}>
          <summary>Notification text</summary>
          <p class="field-hint">
            The text this home starts with. People in the home can reword a
            notification for themselves in the app, and nothing here overwrites
            that. Use Reset to bring back the default text.
          </p>
          ${messages}
          ${
            this._sysAutoDraftSlug
              ? `<div class="row-actions">
                   <button type="button" id="appliance-reset-messages"
                     ${this._sysAutoBusy ? "disabled" : ""}>
                     Reset this home's text to the default
                   </button>
                 </div>`
              : ""
          }
        </details>`
            : ""
        }
        ${
          advanced || supportsCalibration
            ? `
        <details id="appliance-advanced" ${this._sysAutoAdvancedOpen ? "open" : ""}>
          <summary>Advanced</summary>
          <p class="field-hint">
            Thresholds and timings. Any "wait" time must be longer than the
            longest quiet spell of the thing being watched.
          </p>
          ${
            supportsCalibration
              ? `<div class="row-actions">
                   <button type="button" id="appliance-calibrate" ${canCalibrate ? "" : "disabled"}>
                     ${this._applianceCalibrating ? "Calibrating…" : "Calibrate from history"}
                   </button>
                 </div>
                 ${note}`
              : ""
          }
          ${advanced}
        </details>`
            : ""
        }
        <div class="row-actions">
          <button type="button" id="appliance-save" class="primary"
            ${this._sysAutoBusy || !this._sysAutoDraftComplete() ? "disabled" : ""}>
            ${this._sysAutoBusy ? "Saving…" : "Save"}
          </button>
          <button type="button" id="appliance-cancel">Cancel</button>
        </div>
      </div>
    `;

    for (const el of box.querySelectorAll("[data-appliance-key]")) {
      const key = el.getAttribute("data-appliance-key") || "";
      const kind = el.getAttribute("data-appliance-kind") || "text";
      const handler = () => {
        let next;
        if (kind === "bool") next = Boolean(el.checked);
        else if (kind === "int") next = el.value === "" ? 0 : Math.round(Number(el.value));
        else if (kind === "float") next = el.value === "" ? 0 : Number(el.value);
        else if (kind === "time") next = el.value ? `${el.value}:00` : "";
        else next = el.value;
        if ((kind === "int" || kind === "float") && !Number.isFinite(next)) return;
        this._setPath(draft, key, next);

        if (key === "appliance_type") {
          // A washer's five-minute quiet-phase tolerance on a dishwasher would
          // announce the wash partway through its drying phase.
          const preset = (definition.appliance_presets || {})[String(next)];
          if (preset) draft.settings = { ...preset };
          this._renderSysAutoEditor();
          return;
        }
        // Only the save button's enablement depends on other fields; rerendering
        // the whole editor here would fight the cursor while typing.
        const saveBtn = box.querySelector("#appliance-save");
        if (saveBtn) {
          saveBtn.disabled = this._sysAutoBusy || !this._sysAutoDraftComplete();
        }
        const calBtn = box.querySelector("#appliance-calibrate");
        if (calBtn) {
          calBtn.disabled =
            !supportsCalibration ||
            !draft.power_entity_id ||
            this._applianceCalibrating;
        }
      };
      el.addEventListener(el.tagName === "SELECT" ? "change" : "input", handler);
      if (el.type === "checkbox") el.addEventListener("change", handler);
    }

    for (const el of box.querySelectorAll("[data-appliance-weekday]")) {
      el.addEventListener("change", () => {
        const key = el.getAttribute("data-appliance-weekday") || "";
        const index = Number(el.getAttribute("data-weekday-index"));
        const current = new Set(
          (this._getPath(draft, key) || []).map((day) => Number(day))
        );
        if (el.checked) current.add(index);
        else current.delete(index);
        this._setPath(draft, key, [...current].sort((a, b) => a - b));
      });
    }

    for (const el of box.querySelectorAll("[data-appliance-account]")) {
      el.addEventListener("change", () => {
        const key = el.getAttribute("data-appliance-account") || "";
        const username = el.getAttribute("data-appliance-username") || "";
        const current = new Set(
          Array.isArray(this._getPath(draft, key))
            ? this._getPath(draft, key).map(String)
            : []
        );
        if (el.checked) current.add(username);
        else current.delete(username);
        this._setPath(draft, key, [...current]);
      });
    }

    for (const el of box.querySelectorAll("[data-appliance-entities]")) {
      el.addEventListener("change", () => {
        const key = el.getAttribute("data-appliance-entities") || "";
        const entityId = el.getAttribute("data-appliance-entity-id") || "";
        const current = new Set(
          Array.isArray(this._getPath(draft, key))
            ? this._getPath(draft, key).map(String)
            : []
        );
        if (el.checked) current.add(entityId);
        else current.delete(entityId);
        this._setPath(draft, key, [...current]);
        // Unlike recipients, this list can be required, so it decides whether
        // the form may be saved.
        const saveBtn = box.querySelector("#appliance-save");
        if (saveBtn) {
          saveBtn.disabled = this._sysAutoBusy || !this._sysAutoDraftComplete();
        }
      });
    }

    box.querySelector("#appliance-messages")?.addEventListener("toggle", (ev) => {
      this._sysAutoMessagesOpen = Boolean(ev.target?.open);
    });
    box.querySelector("#appliance-reset-messages")?.addEventListener("click", () => {
      void this._resetSysAutoMessages();
    });
    box.querySelector("#appliance-advanced")?.addEventListener("toggle", (ev) => {
      this._sysAutoAdvancedOpen = Boolean(ev.target?.open);
    });
    box.querySelector("#appliance-save")?.addEventListener("click", () => {
      void this._saveSysAutoDraft();
    });
    box.querySelector("#appliance-cancel")?.addEventListener("click", () => {
      this._cancelSysAutoDraft();
    });
    box.querySelector("#appliance-calibrate")?.addEventListener("click", () => {
      void this._calibrateAppliance();
    });
  }

  _sysAutoStateLabel(row) {
    if (!row?.enabled) return "Off";
    if (row?.definition_id === "alarm_triggered") {
      const panelState =
        this._hass?.states?.[row?.instance?.panel_entity_id]?.state;
      if (!panelState || panelState === "unavailable" || panelState === "unknown") {
        return "—";
      }
      return panelState.replace(/_/g, " ").replace(/^./, (c) => c.toUpperCase());
    }
    const state = this._hass?.states?.[row.running_entity_id]?.state;
    if (state === "on") return "Running";
    if (state === "off") return "Idle";
    return "—";
  }

  _sysAutoSummaryFor(row) {
    // One line of "what is this wired to", per definition.
    const instance = row?.instance || {};
    if (row?.definition_id === "doorbell") {
      return String(
        instance.trigger_source === "webhook"
          ? row.webhook_path || "webhook"
          : instance.event_entity_id || ""
      );
    }
    if (row?.definition_id === "alarm_triggered") {
      return String(instance.panel_entity_id || "");
    }
    if (row?.definition_id === "main_door_blink") {
      return String(instance.door_entity_id || "");
    }
    return String(instance.power_entity_id || "");
  }

  _renderSysAutoView() {
    const root = this._root();
    const box = root?.getElementById("appliances-root");
    if (!box) return;
    // The editor opens inside a card (_placeSysAutoEditor). Park it back in
    // the panel first, or redrawing the cards below would destroy it.
    const editor = root.getElementById("appliance-editor");
    const panel = root.getElementById("appliances-panel");
    if (editor && panel && editor.parentElement !== panel) panel.appendChild(editor);

    // The add buttons live in each definition card's header now; the old
    // bottom bar element stays in the template but renders nothing.
    const addBar = root.getElementById("sysauto-add-bar");
    if (addBar) {
      addBar.innerHTML = "";
      addBar.hidden = true;
    }

    if (this._sysAutoLoading && !this._sysAutoLoaded) {
      box.innerHTML = '<p class="empty">Loading…</p>';
      this._renderSysAutoEditor();
      return;
    }

    const sections = this._sysAutoDefs
      .map((definition) => {
        const rows = this._sysAutoRows.filter(
          (row) => row?.definition_id === definition.id
        );
        const title = this._escapeHtml(String(definition.title || definition.id));
        const blurb = this._escapeHtml(String(definition.description || ""));
        const cardHead = `
          <div class="sysauto-card-head">
            <div>
              <div class="sysauto-card-title">${title}</div>
              <p class="sysauto-card-blurb">${blurb}</p>
            </div>
            <button type="button" class="sysauto-add-btn"
              data-definition-id="${this._escapeHtml(String(definition.id))}"
              ${this._sysAutoBusy || this._sysAutoDraft ? "disabled" : ""}>
              + Add
            </button>
          </div>
        `;
        if (!rows.length) {
          return `<section class="sysauto-card" data-definition-id="${this._escapeHtml(String(definition.id))}">${cardHead}<p class="empty">None yet.</p></section>`;
        }
        const body = rows
          .map((row) => {
            const slug = this._escapeHtml(String(row?.slug || ""));
            const defId = this._escapeHtml(String(row?.definition_id || ""));
            const name = this._escapeHtml(
              String(row?.instance?.name || row?.slug || "")
            );
            const wiring = this._escapeHtml(this._sysAutoSummaryFor(row));
            // Only the doorbell has anything to check: an appliance that is
            // wired to the wrong plug reports the wrong watts, which is
            // visible. A doorbell wired to the wrong event reports nothing.
            const checkBtn =
              row?.definition_id === "doorbell"
                ? `<button type="button" class="sysauto-diag-btn"
                     data-slug="${slug}">Check</button>`
                : "";
            return `
              <tr data-slug="${slug}">
                <td>${name}</td>
                <td>${this._escapeHtml(this._sysAutoStateLabel(row))}</td>
                <td><code>${wiring}</code></td>
                <td>
                  <div class="row-actions">
                    ${checkBtn}
                    <button type="button" class="sysauto-toggle-btn"
                      data-definition-id="${defId}" data-slug="${slug}"
                      data-enabled="${row?.enabled ? "1" : "0"}">
                      ${row?.enabled ? "Turn off" : "Turn on"}
                    </button>
                    <button type="button" class="sysauto-edit-btn"
                      data-definition-id="${defId}" data-slug="${slug}">Edit</button>
                    <button type="button" class="sysauto-delete-btn danger"
                      data-definition-id="${defId}" data-slug="${slug}">Remove</button>
                  </div>
                </td>
              </tr>
            `;
          })
          .join("");
        return `
          <section class="sysauto-card" data-definition-id="${this._escapeHtml(String(definition.id))}">
            ${cardHead}
            <table class="backup-table">
              <thead><tr><th>Name</th><th>State</th><th>Uses</th><th>Actions</th></tr></thead>
              <tbody>${body}</tbody>
            </table>
            ${definition.id === "doorbell" ? this._doorbellDiagnosticsHtml() : ""}
          </section>
        `;
      })
      .join("");

    box.innerHTML =
      sections || '<p class="empty">This version of Finest has no ready-made automations.</p>';

    for (const btn of box.querySelectorAll(".sysauto-add-btn")) {
      btn.addEventListener("click", () => {
        this._startSysAutoDraft(btn.getAttribute("data-definition-id") || "", null);
      });
    }

    for (const btn of box.querySelectorAll(".sysauto-toggle-btn")) {
      btn.addEventListener("click", () => {
        void this._setSysAutoEnabled(
          btn.getAttribute("data-definition-id") || "",
          btn.getAttribute("data-slug") || "",
          btn.getAttribute("data-enabled") !== "1"
        );
      });
    }
    for (const btn of box.querySelectorAll(".sysauto-edit-btn")) {
      btn.addEventListener("click", () => {
        this._startSysAutoDraft(
          btn.getAttribute("data-definition-id") || "",
          btn.getAttribute("data-slug") || ""
        );
      });
    }
    for (const btn of box.querySelectorAll(".sysauto-delete-btn")) {
      btn.addEventListener("click", () => {
        void this._deleteSysAuto(
          btn.getAttribute("data-definition-id") || "",
          btn.getAttribute("data-slug") || ""
        );
      });
    }
    for (const btn of box.querySelectorAll(".sysauto-diag-btn")) {
      btn.addEventListener("click", () => {
        void this._loadDoorbellDiagnostics(btn.getAttribute("data-slug") || "");
      });
    }
    const testBtn = box.querySelector("#doorbell-test-ring");
    if (testBtn) {
      testBtn.addEventListener("click", () => {
        void this._testDoorbellRing(this._doorbellDiagSlug);
      });
    }
    const closeBtn = box.querySelector("#doorbell-diag-close");
    if (closeBtn) {
      closeBtn.addEventListener("click", () => {
        this._doorbellDiagSlug = "";
        this._doorbellDiag = null;
        this._doorbellTestResult = null;
        this._renderSysAutoView();
      });
    }
    if (this._sysAutoBusy) {
      for (const btn of box.querySelectorAll("button")) btn.disabled = true;
    }
    this._paintDoorbellDiagnostics();

    this._renderSysAutoEditor();
  }

  // --- Doorbell diagnostics -------------------------------------------------
  //
  // A doorbell fails silently in three different ways -- the event entity
  // reports a type we do not listen for, no phone has ever reported a
  // push-to-start token, nothing has ever posted to the webhook -- and all
  // three look identical from outside: a doorbell that did not ring. The
  // server owns the whole vocabulary (see ``doorbell.evaluate_trigger``); this
  // is a lookup table over it, the same shape as the LAN DNS readout.

  _doorbellProbeBadges(status) {
    const byStatus = {
      ok: [["Working", "on"], "ok"],
      webhook_ok: [["Working", "on"], "ok"],
      never_fired: [["Not rung yet", "warn"], "warn"],
      webhook_waiting: [["Waiting", "warn"], "warn"],
      not_configured: [["Not configured", "warn"], "warn"],
      entity_missing: [["Missing", "off"], "fail"],
      entity_unavailable: [["Unavailable", "off"], "fail"],
      no_ring_event: [["Wrong event", "off"], "fail"],
      unknown: [["Unknown", "warn"], "warn"],
    };
    return byStatus[String(status || "unknown")] || byStatus.unknown;
  }

  _doorbellSnapshotText(code) {
    switch (String(code || "")) {
      case "ok":
        return "picture";
      case "from_stream":
        return "picture, from video";
      case "no_camera":
        return "no camera";
      case "timeout":
        return "camera too slow";
      case "failed":
        return "camera error";
      default:
        return "—";
    }
  }

  /// Who or what a recorded ring came from, in words.
  _doorbellSourceText(code) {
    const names = {
      event_entity: "Doorbell",
      webhook: "Webhook",
      manual: "Finest app",
      test: "Test ring",
    };
    return names[String(code || "")] || String(code || "");
  }

  _doorbellDecisionText(ring) {
    if (ring.source === "manual") return "Opened without a ring";
    const reason = String(ring.reason || "");
    switch (String(ring.outcome || "")) {
      case "auto":
        return "Opening on its own";
      case "pre_armed":
        return "Next visitor let in";
      case "ask":
        return reason === "allowance spent for today"
          ? "Asked: no openings left today"
          : "Asked the household";
      case "ignored":
        return reason ? `Ignored: ${reason}` : "Ignored";
      case "silent":
        return "No alert";
      default:
        return reason;
    }
  }

  /// What a real ring would do right now, from the test ring's decision.
  _doorbellTestText(result) {
    switch (String(result.outcome || "")) {
      case "auto":
        return "A real ring now would open the door on its own.";
      case "pre_armed":
        return "A real ring now would open the door: Let the next visitor in is on.";
      case "ask":
        return result.reason === "allowance spent for today"
          ? "A real ring now would ask the household: no openings are left today."
          : "A real ring now would ask the household before opening.";
      default:
        return "";
    }
  }

  /// Server sentences carry ISO timestamps; show them as the reader's time.
  _readableTimes(text) {
    return String(text || "").replace(
      /\d{4}-\d{2}-\d{2}T\d{2}:\d{2}(?::\d{2}(?:\.\d+)?)?(?:Z|[+-]\d{2}:\d{2})?/g,
      (iso) => this._formatBackupWhen(iso)
    );
  }

  _doorbellDiagnosticsHtml() {
    if (!this._doorbellDiagSlug) return "";
    const name = this._escapeHtml(
      String(this._doorbellDiag?.name || this._doorbellDiagSlug)
    );
    if (this._doorbellDiagLoading && !this._doorbellDiag) {
      return `<p class="empty">Checking ${name}…</p>`;
    }

    const rings = Array.isArray(this._doorbellDiag?.recent_rings)
      ? this._doorbellDiag.recent_rings
      : [];
    const history = rings.length
      ? rings
          .map((ring) => {
            const surfaces = [];
            if (ring.notified) surfaces.push("notified");
            surfaces.push(this._doorbellSnapshotText(ring.snapshot));
            return `
              <tr>
                <td>${this._escapeHtml(this._formatBackupWhen(ring.at))}</td>
                <td>${this._escapeHtml(this._doorbellSourceText(ring.source))}</td>
                <td><code>${this._escapeHtml(String(ring.event_type || "—"))}</code></td>
                <td>${this._escapeHtml(this._doorbellDecisionText(ring))}</td>
                <td>${this._escapeHtml(surfaces.join(", "))}</td>
                <td>${ring.unlocked ? "opened" : "—"}</td>
              </tr>`;
          })
          .join("")
      : "";

    return `
      <div class="sysauto-diag">
        <h3>Checking ${name}</h3>
        <div id="doorbell-probe" class="status-card" hidden></div>
        <div id="doorbell-surfaces" class="status-card" hidden></div>
        <div class="row-actions">
          <button type="button" id="doorbell-test-ring"
            ${this._doorbellTesting ? "disabled" : ""}>
            Test ring: does not unlock the door
          </button>
          <button type="button" id="doorbell-diag-close">Close</button>
        </div>
        <div id="doorbell-test-result" class="status-card" hidden></div>
        ${
          history
            ? `<table class="backup-table">
                 <thead><tr><th>When</th><th>Source</th><th>Event</th>
                   <th>Decision</th><th>Alerts</th><th>Door</th></tr></thead>
                 <tbody>${history}</tbody>
               </table>`
            : `<p class="empty">No rings recorded yet.</p>`
        }
      </div>`;
  }

  _paintDoorbellDiagnostics() {
    const root = this._root();
    if (!root || !this._doorbellDiagSlug) return;

    const probe = root.getElementById("doorbell-probe");
    if (probe) {
      const trigger = this._doorbellDiag?.trigger;
      if (this._doorbellDiagError) {
        this._fillStatusCard(probe, {
          title: "Ring detection",
          badges: [["Unavailable", "off"]],
          note: this._doorbellDiagError,
          tone: "fail",
        });
      } else if (trigger) {
        const [badge, tone] = this._doorbellProbeBadges(trigger.status);
        const types = Array.isArray(trigger.event_types)
          ? trigger.event_types.join(", ")
          : "";
        this._fillStatusCard(probe, {
          title: "Ring detection",
          badges: [badge],
          meta:
            trigger.trigger_source === "webhook"
              ? this._doorbellDiag?.webhook_path || ""
              : [trigger.event_entity_id, types && `sends ${types}`]
                  .filter(Boolean)
                  .join(" · "),
          note: this._readableTimes(trigger.summary),
          tone,
        });
      }
    }

    const surfaces = root.getElementById("doorbell-surfaces");
    if (surfaces && this._doorbellDiag?.surfaces) {
      const s = this._doorbellDiag.surfaces;
      const devices = Number(s.devices || 0);
      this._fillStatusCard(surfaces, {
        title: "Phones this ring can reach",
        badges: [[`Notifications: ${devices}`, devices > 0 ? "on" : "off"]],
        note:
          devices === 0
            ? "No phone is set up for notifications. Sign in to the Finest " +
              "app on a phone and allow notifications."
            : "",
        tone: devices === 0 ? "fail" : "ok",
      });
    }

    const result = root.getElementById("doorbell-test-result");
    if (result && this._doorbellTestResult) {
      const r = this._doorbellTestResult;
      const ok = Boolean(r.ok);
      this._fillStatusCard(result, {
        title: "Test ring",
        badges: [[ok ? "Sent" : "Failed", ok ? "on" : "off"]],
        note: ok
          ? `${this._doorbellTestText(r)} Watch your phone, then press Check ` +
            "again. The result appears in the list below."
          : String(r.message || "Could not send a test ring."),
        tone: ok ? "ok" : "fail",
      });
    } else if (result) {
      result.hidden = true;
    }
  }

  async _loadDoorbellDiagnostics(slug) {
    if (!slug) return;
    this._doorbellDiagSlug = slug;
    this._doorbellDiagLoading = true;
    this._doorbellDiagError = "";
    this._renderSysAutoView();
    try {
      this._doorbellDiag = await this._call(
        "finest_app/get_doorbell_diagnostics",
        { slug }
      );
    } catch (e) {
      // Rendered as the probe's own failure rather than only in the global
      // banner: a diagnostic that vanishes reads as the fault it was meant to
      // report on.
      this._doorbellDiag = null;
      this._doorbellDiagError = this._formatWsError(e);
    } finally {
      this._doorbellDiagLoading = false;
      this._renderSysAutoView();
    }
  }

  async _testDoorbellRing(slug) {
    if (!slug || this._doorbellTesting) return;
    this._doorbellTesting = true;
    this._renderSysAutoView();
    try {
      const res = await this._call("finest_app/test_doorbell_ring", { slug });
      this._doorbellTestResult = { ok: true, ...res };
    } catch (e) {
      this._doorbellTestResult = { ok: false, message: this._formatWsError(e) };
    } finally {
      this._doorbellTesting = false;
      this._renderSysAutoView();
    }
  }

  _renderConfigBackups() {
    const root = this._root();
    const box = root?.getElementById("config-backups-root");
    if (!box) return;
    if (this._configBackupsLoading && this._configBackups.length === 0) {
      box.innerHTML = '<p class="empty">Loading backups…</p>';
      return;
    }
    if (!this._configBackups.length) {
      box.innerHTML =
        '<p class="empty">No backups yet. Turn on automatic backups or create a manual backup.</p>';
      return;
    }
    const scopes = this._configBackupScopes.length
      ? this._configBackupScopes
      : [{ id: "full", label: "All settings" }];
    const rows = this._configBackups
      .map((backup) => {
        const id = String(backup?.id || "");
        const when = this._formatBackupWhen(backup?.created_at);
        const kind = String(backup?.kind || "automated");
        const kindLabel = kind === "manual" ? "Manual" : "Automatic";
        const scopeOptions = scopes
          .map(
            (scope) =>
              `<option value="${this._escapeHtml(scope.id)}">${this._escapeHtml(scope.label)}</option>`
          )
          .join("");
        const deleteBtn =
          kind === "manual"
            ? `<button type="button" class="danger backup-delete-btn" data-backup-id="${this._escapeHtml(id)}">Delete</button>`
            : "";
        return `
          <tr data-backup-id="${this._escapeHtml(id)}">
            <td>${this._escapeHtml(when)}</td>
            <td>${this._escapeHtml(kindLabel)}</td>
            <td><code>${this._escapeHtml(id)}</code></td>
            <td>
              <div class="backup-row-actions">
                <select class="backup-scope-select" data-backup-id="${this._escapeHtml(id)}">
                  ${scopeOptions}
                </select>
                <button type="button" class="primary backup-preview-btn" data-backup-id="${this._escapeHtml(id)}">Preview changes</button>
                ${deleteBtn}
              </div>
            </td>
          </tr>
        `;
      })
      .join("");
    box.innerHTML = `
      <table class="backup-table">
        <thead>
          <tr><th>When</th><th>Type</th><th>Backup ID</th><th>Actions</th></tr>
        </thead>
        <tbody>${rows}</tbody>
      </table>
    `;
    for (const btn of box.querySelectorAll(".backup-preview-btn")) {
      btn.addEventListener("click", () => {
        const backupId = btn.getAttribute("data-backup-id") || "";
        const select = btn.closest("tr")?.querySelector(".backup-scope-select");
        const scope = select?.value || "full";
        void this._openConfigBackupModal(backupId, scope);
      });
    }
    for (const btn of box.querySelectorAll(".backup-delete-btn")) {
      btn.addEventListener("click", () => {
        const backupId = btn.getAttribute("data-backup-id") || "";
        void this._deleteManualConfigBackup(backupId);
      });
    }
  }

  _closeConfigBackupModal() {
    const modal = this._root()?.getElementById("config-backup-modal");
    if (modal) modal.hidden = true;
    this._configBackupModal = { backupId: "", scope: "full" };
    this._configBackupDiff = null;
    this._configBackupDiffLoading = false;
    this._configBackupRestoreBusy = false;
    this._syncConfigBackupModal();
  }

  _syncConfigBackupModal() {
    const root = this._root();
    if (!root) return;
    const modal = root.getElementById("config-backup-modal");
    const subtitle = root.getElementById("config-backup-modal-subtitle");
    const summary = root.getElementById("config-backup-diff-summary");
    const list = root.getElementById("config-backup-diff-list");
    const details = root.getElementById("config-backup-diff-details");
    const restoreBtn = root.getElementById("confirm-config-backup-restore");
    if (!modal || !summary || !list || !restoreBtn) return;

    const { backupId, scope } = this._configBackupModal;
    const scopeLabel = this._scopeLabel(scope);
    if (subtitle) {
      subtitle.textContent = backupId
        ? `Backup ${backupId} · Restores: ${scopeLabel}`
        : "";
    }

    if (this._configBackupDiffLoading) {
      summary.innerHTML = '<p class="empty">Loading changes…</p>';
      list.innerHTML = "";
      restoreBtn.disabled = true;
      return;
    }

    const diff = this._configBackupDiff;
    if (!diff) {
      summary.innerHTML = '<p class="empty">No preview loaded.</p>';
      list.innerHTML = "";
      restoreBtn.disabled = true;
      return;
    }

    const s = diff.summary || {};
    const destructive = Boolean(s.destructive);
    const categories = Array.isArray(s.categories) ? s.categories.join(", ") : "";
    summary.innerHTML = `
      <div class="backup-summary-grid">
        <div class="backup-summary-card"><strong>${Number(s.added || 0)}</strong>Added</div>
        <div class="backup-summary-card ${destructive ? "destructive" : ""}"><strong>${Number(s.removed || 0)}</strong>Removed</div>
        <div class="backup-summary-card"><strong>${Number(s.changed || 0)}</strong>Changed</div>
      </div>
      <p class="field-hint">Affects: ${this._escapeHtml(categories || "nothing")}</p>
      ${
        destructive
          ? '<p class="warn"><strong>Careful:</strong> this restore removes things that exist now but are not in the backup.</p>'
          : ""
      }
    `;

    const items = Array.isArray(diff.details) ? diff.details : [];
    if (!items.length) {
      list.innerHTML =
        '<li class="backup-diff-item"><span class="backup-diff-path">Nothing would change.</span></li>';
      if (details) details.open = false;
    } else {
      list.innerHTML = items
        .map((row) => {
          const kind = String(row?.kind || "changed");
          const storeKey = this._escapeHtml(row?.store_key || "");
          const path = this._escapeHtml(row?.path || "$");
          const before = this._escapeHtml(JSON.stringify(row?.before ?? null, null, 2));
          const after = this._escapeHtml(JSON.stringify(row?.after ?? null, null, 2));
          return `
            <li class="backup-diff-item">
              <div>
                <span class="backup-diff-kind ${kind}">${kind}</span>
                <span class="backup-diff-path">${storeKey}: ${path}</span>
              </div>
              <div class="backup-diff-values">Before: ${before}\nAfter: ${after}</div>
            </li>
          `;
        })
        .join("");
    }

    restoreBtn.disabled = this._configBackupRestoreBusy;
    restoreBtn.textContent = this._configBackupRestoreBusy ? "Restoring…" : "Restore";
  }

  async _openConfigBackupModal(backupId, scope) {
    if (!this._hass || !backupId) return;
    const shown = { backupId, scope: scope || "full" };
    this._configBackupModal = shown;
    this._configBackupDiff = null;
    this._configBackupDiffLoading = true;
    const modal = this._root()?.getElementById("config-backup-modal");
    if (modal) modal.hidden = false;
    this._syncConfigBackupModal();
    try {
      const diff = await this._call("finest_app/get_config_backup_diff", {
        backup_id: backupId,
        scope: scope || "full",
      });
      // Another backup was opened meanwhile: this is not its preview.
      if (this._configBackupModal !== shown) return;
      this._configBackupDiff = diff || null;
    } catch (e) {
      if (this._configBackupModal !== shown) return;
      this._error = String(e?.message || e);
      this._syncError();
      this._closeConfigBackupModal();
    } finally {
      if (this._configBackupModal !== shown) return;
      this._configBackupDiffLoading = false;
      this._syncConfigBackupModal();
    }
  }

  async _restoreConfigBackupFromModal() {
    if (!this._hass || this._configBackupRestoreBusy) return;
    const { backupId, scope } = this._configBackupModal;
    if (!backupId) return;
    const scopeLabel = this._scopeLabel(scope);
    const removed = Number(this._configBackupDiff?.summary?.removed || 0);
    const warn =
      removed > 0
        ? `\n\nThis will remove ${removed} item(s) that are not in the backup.`
        : "";
    if (
      !confirm(
        `Restore "${scopeLabel}" from backup ${backupId}? This replaces the current Finest settings it covers.${warn}`
      )
    ) {
      return;
    }
    this._configBackupRestoreBusy = true;
    this._syncConfigBackupModal();
    // A device list waiting to be saved is from before the restore.
    if (this._relatedSaveTimer != null) clearTimeout(this._relatedSaveTimer);
    this._relatedSaveTimer = null;
    try {
      await this._call("finest_app/restore_config_backup", {
        backup_id: backupId,
        scope: scope || "full",
      });
      // Every tab holds lists read before the restore, and the next tick in one
      // of them wrote them back. Start over with what the home has now.
      globalThis.location.reload();
    } catch (e) {
      this._error = String(e?.message || e);
      this._syncError();
    } finally {
      this._configBackupRestoreBusy = false;
      this._syncConfigBackupModal();
    }
  }

  // ── Names, edited on the Devices page ───────────────────────────────────
  // One field per entity in the picked language. Edits are kept per (entity,
  // language) in _translationDirty and saved a moment after typing stops
  // (set_entity_labels_batch); the tile preview comes from
  // preview_entity_labels while typing.

  _isDevicesNameInputFocused() {
    const el = this._root()?.activeElement;
    return (
      el instanceof HTMLInputElement &&
      el.hasAttribute("data-name-entity-id") &&
      Boolean(el.closest("#related-root"))
    );
  }

  /** A Finest name of its own, in `locale` (or in either language). */
  _translationEntityHasCustomLabel(ent, locale = null) {
    const custom = ent?.has_custom_label;
    if (!custom) {
      const labels = ent?.labels || {};
      if (locale) return Boolean(String(labels[locale] || "").trim());
      return Boolean((labels.en || "").trim() || (labels.sr || "").trim());
    }
    if (locale) return Boolean(custom[locale]);
    return Boolean(custom.en || custom.sr);
  }

  _findTranslationEntity(entityId) {
    const cat = this._translationCatalog;
    const id = String(entityId || "").trim().toLowerCase();
    if (!cat?.sections || !id) return null;
    if (this._translationEntityIndex?.catalog !== cat) {
      const map = new Map();
      for (const sec of cat.sections) {
        for (const ent of sec.entities || []) {
          const eid = String(ent?.entity_id || "").trim().toLowerCase();
          if (eid && !map.has(eid)) map.set(eid, ent);
        }
      }
      this._translationEntityIndex = { catalog: cat, map };
    }
    return this._translationEntityIndex.map.get(id) || null;
  }

  _translationTilePreview(ent, locale, sort) {
    return (
      ent.preview_by_sort_and_locale?.[sort]?.[locale] ||
      ent.resolved_full_by_locale?.[locale] ||
      ent.ha_friendly_name ||
      ent.entity_id ||
      ""
    );
  }

  _applyEntityPreviewPatches(entities) {
    if (!entities || typeof entities !== "object") return;
    for (const [eid, patch] of Object.entries(entities)) {
      const ent = this._findTranslationEntity(eid);
      if (!ent || !patch) continue;
      if (patch.labels) ent.labels = { ...patch.labels };
      if (patch.has_custom_label) ent.has_custom_label = { ...patch.has_custom_label };
      if (patch.resolved_full_by_locale) {
        ent.resolved_full_by_locale = { ...patch.resolved_full_by_locale };
      }
      if (patch.preview_by_sort_and_locale) {
        ent.preview_by_sort_and_locale = JSON.parse(
          JSON.stringify(patch.preview_by_sort_and_locale)
        );
      }
    }
  }

  /** What is still waiting to be saved wins over the older names an answer
   * (a save, a preview, a reload) carried. */
  _reapplyDirtyLabels() {
    for (const u of this._translationDirty.values()) {
      const ent = this._findTranslationEntity(u.entity_id);
      if (ent) ent.labels = { ...(ent.labels || {}), [u.locale_tag]: u.label };
    }
  }

  _labelsForEntity(entityId) {
    const out = { en: "", sr: "" };
    if (!entityId) return out;
    const stored = this._findTranslationEntity(entityId)?.labels || {};
    const locale = this._namesLocale();
    const input = this._root()
      ?.getElementById("related-root")
      ?.querySelector(
        `input[data-name-entity-id="${CSS.escape(entityId)}"][data-locale="${locale}"]`
      );
    for (const loc of ["en", "sr"]) {
      // Only the picked language is on screen; the other keeps its stored name
      // rather than previewing as if it had been cleared.
      out[loc] = (loc === locale && input ? input.value : stored[loc] ?? "").trim();
    }
    return out;
  }

  /** The language the Devices page names things in: the one picked here
   * last, else the one Home Assistant runs in — the language the household
   * actually uses. */
  _namesLocale() {
    if (!this._translationLocale) {
      let saved = "";
      try {
        saved = window.localStorage.getItem("finest.panel.namesLocale") || "";
      } catch {
        /* storage unavailable: fall back to Home Assistant's language */
      }
      this._translationLocale = ["en", "sr"].includes(saved)
        ? saved
        : this._dashboardPreviewLocaleTag();
    }
    return this._translationLocale;
  }

  _setNamesLocale(locale) {
    if (!["en", "sr"].includes(locale) || locale === this._namesLocale()) return;
    this._translationLocale = locale;
    try {
      window.localStorage.setItem("finest.panel.namesLocale", locale);
    } catch {
      /* remembered for this visit only */
    }
    this._syncNamesLocaleChips();
    this._scheduleRelatedVisibilityRender(true);
  }

  _syncNamesLocaleChips() {
    const current = this._namesLocale();
    for (const btn of this._root()?.querySelectorAll("#translation-locale-picker button[data-locale]") || []) {
      const on = btn.getAttribute("data-locale") === current;
      btn.classList.toggle("active", on);
      btn.setAttribute("aria-pressed", on ? "true" : "false");
    }
  }

  /** The tile the Devices page previews: the sort the starting dashboard is
   * saved with (Starting dashboard › Sort by), by room when it has none. */
  _devicesPreviewSort() {
    const saved = this._dashboardTemplate
      ? this._dashboardTemplate?.template?.dashboardSortMode
      : this._devicesTemplateSortMode;
    const mode = String(saved || "").trim().toLowerCase();
    return ["room", "device", "custom"].includes(mode) ? mode : "room";
  }

  async _ensureDevicesPreviewSort() {
    if (this._dashboardTemplate || this._devicesTemplateSortMode !== null) return;
    if (this._devicesTemplateSortLoading || !this._hass) return;
    this._devicesTemplateSortLoading = true;
    try {
      const tpl = await this._call("finest_app/get_dashboard_template", {});
      this._devicesTemplateSortMode = String(tpl?.template?.dashboardSortMode || "");
    } catch {
      this._devicesTemplateSortMode = "";
    } finally {
      this._devicesTemplateSortLoading = false;
    }
    if (this._mainTab === "related") this._updateTranslationPreviewCells();
  }

  /** Refresh the tile previews and Custom pills on screen, for `entityIds`
   * or for everything. */
  _updateTranslationPreviewCells(entityIds = null) {
    const box = this._root()?.getElementById("related-root");
    if (!box) return;
    const wanted = entityIds
      ? new Set(entityIds.map((id) => String(id || "").trim().toLowerCase()))
      : null;
    const locale = this._namesLocale();
    const sort = this._devicesPreviewSort();
    for (const row of box.querySelectorAll("[data-name-row]")) {
      const eid = String(row.getAttribute("data-name-row") || "");
      if (wanted && !wanted.has(eid)) continue;
      const ent = this._findTranslationEntity(eid);
      if (!ent) continue;
      const cell = row.querySelector(".devices-tile-text");
      if (cell) {
        const text = this._translationTilePreview(ent, locale, sort);
        cell.textContent = text;
        cell.title = text;
      }
      const pill = row.querySelector(".translation-custom-pill");
      if (pill) pill.hidden = !this._translationEntityHasCustomLabel(ent, locale);
    }
  }

  _scheduleTranslationPreviewRefresh(entityId) {
    if (!entityId || !this._hass) return;
    const prev = this._translationPreviewTimers.get(entityId);
    if (prev) clearTimeout(prev);
    const timer = setTimeout(() => {
      this._translationPreviewTimers.delete(entityId);
      void this._refreshTranslationPreviews([entityId]);
    }, 350);
    this._translationPreviewTimers.set(entityId, timer);
  }

  async _refreshTranslationPreviews(entityIds) {
    if (!this._hass || !entityIds?.length) return;
    const entities = [];
    for (const eid of entityIds) {
      if (!this._findTranslationEntity(eid)) continue;
      entities.push({
        entity_id: eid,
        labels: this._labelsForEntity(eid),
      });
    }
    if (!entities.length) return;
    try {
      const res = await this._call("finest_app/preview_entity_labels", {
        username: this._username(),
        entities,
      });
      this._applyEntityPreviewPatches(res?.entities);
      this._reapplyDirtyLabels();
      this._updateTranslationPreviewCells(entityIds);
    } catch {
      /* keep last preview on transient errors */
    }
  }

  _ensureTranslationCatalog() {
    if (!this._translationCatalog && !this._translationLoading) {
      void this._loadTranslationCatalog(false);
    }
  }

  async _loadTranslationCatalog(force) {
    if (!this._hass) return;
    if (this._translationLoading) {
      if (force) this._translationReloadAgain = true;
      return;
    }
    if (this._translationCatalog && !force) return;
    // Names typed but not saved yet go first, so a reload does not drop them.
    if (this._translationDirty.size) await this._flushTranslationSaves();
    this._translationLoading = true;
    this._syncRelatedVisibilityChrome();
    try {
      const res = await this._call("finest_app/get_translation_catalog", {
        username: this._username(),
        group_by_sort: "device",
      });
      this._translationCatalog = res || null;
      this._translationCanEdit = Boolean(res?.can_edit_labels);
      this._reapplyDirtyLabels();
    } catch (e) {
      // Keep the names already on screen; say why new ones are missing.
      this._error = String(e?.message || e);
      this._syncError();
    } finally {
      this._translationLoading = false;
      this._syncRelatedVisibilityChrome();
      if (this._translationReloadAgain) {
        this._translationReloadAgain = false;
        void this._loadTranslationCatalog(true);
      } else if (this._mainTab === "related") {
        this._scheduleRelatedVisibilityRender(true);
      }
    }
  }

  /** After the app's list changed: entities just switched on get a name field
   * once the catalog knows them. */
  _refreshTranslationCatalogAfterVisibility() {
    if (!this._translationCatalog) return;
    const shown = [
      ...this._relatedVisibilitySelected,
      ...this._manualEntityIdsForAvailability(),
    ];
    if (shown.some((id) => this._hass?.states?.[id] && !this._findTranslationEntity(id))) {
      void this._loadTranslationCatalog(true);
    }
  }

  _translationDirtyKey(entityId, locale) {
    return `${entityId}::${locale}`;
  }

  _markTranslationDirty(entityId, locale, value) {
    this._translationDirty.set(this._translationDirtyKey(entityId, locale), {
      entity_id: entityId,
      locale_tag: locale,
      label: value,
    });
    this._syncRelatedVisibilityChrome();
  }

  _scheduleTranslationFlush(delay = 800) {
    if (this._translationFlushTimer != null) clearTimeout(this._translationFlushTimer);
    this._translationFlushTimer = setTimeout(() => {
      this._translationFlushTimer = null;
      void this._flushTranslationSaves();
    }, delay);
  }

  async _flushTranslationSaves() {
    if (this._translationFlushTimer != null) {
      clearTimeout(this._translationFlushTimer);
      this._translationFlushTimer = null;
    }
    if (!this._hass || !this._translationCanEdit || this._translationDirty.size === 0) return;
    // The save in flight sends the rest when it ends.
    if (this._translationSaving) return;
    const updates = [...this._translationDirty.values()].slice(0, ENTITY_LABELS_BATCH_MAX);
    for (const u of updates) {
      this._translationDirty.delete(this._translationDirtyKey(u.entity_id, u.locale_tag));
    }
    this._translationSaving = true;
    this._syncRelatedVisibilityChrome();
    let ok = false;
    try {
      const res = await this._call("finest_app/set_entity_labels_batch", {
        username: this._username(),
        updates,
      });
      this._applyEntityPreviewPatches(res?.entities);
      this._reapplyDirtyLabels();
      this._updateTranslationPreviewCells([
        ...new Set(updates.map((u) => u.entity_id).filter(Boolean)),
      ]);
      ok = true;
    } catch (e) {
      this._error = String(e?.message || e);
      for (const u of updates) {
        const key = this._translationDirtyKey(u.entity_id, u.locale_tag);
        // Something typed since is newer than what failed to save.
        if (!this._translationDirty.has(key)) this._translationDirty.set(key, u);
      }
    } finally {
      this._translationSaving = false;
      this._noteDevicesSaved("names", ok);
      if (ok && this._translationDirty.size) void this._flushTranslationSaves();
    }
  }

  _onDevicesNameInput(input) {
    const entityId = String(input.getAttribute("data-name-entity-id") || "")
      .trim()
      .toLowerCase();
    const locale = input.getAttribute("data-locale") === "sr" ? "sr" : "en";
    if (!entityId || !this._translationCanEdit) return;
    const value = input.value.trim();
    // The same entity can sit under two devices (a light group): keep both
    // fields in step.
    const box = this._root()?.getElementById("related-root");
    for (const other of box?.querySelectorAll(
      `input[data-name-entity-id="${CSS.escape(entityId)}"][data-locale="${locale}"]`
    ) || []) {
      if (other !== input) other.value = input.value;
    }
    this._markTranslationDirty(entityId, locale, value);
    const ent = this._findTranslationEntity(entityId);
    if (ent) {
      ent.labels = { ...(ent.labels || {}), [locale]: value };
      ent.has_custom_label = ent.has_custom_label || { en: false, sr: false };
      const ha = String(ent.ha_friendly_name || "").trim();
      ent.has_custom_label[locale] =
        value.length > 0 && value.toLowerCase() !== ha.toLowerCase();
    }
    this._updateTranslationPreviewCells([entityId]);
    this._scheduleTranslationPreviewRefresh(entityId);
    this._scheduleTranslationFlush();
  }

  _ensureOwnerRoleCheckboxEvents() {
    if (this._ownerRoleCheckboxEventsBound) return;
    const root = this._root();
    if (!root) return;
    this._ownerRoleCheckboxEventsBound = true;
    const onRoleChange = (ev) => {
      const target = ev.target;
      if (
        !(target instanceof HTMLInputElement) ||
        (target.type !== "checkbox" && target.type !== "radio")
      ) {
        return;
      }
      const host = target.closest(
        "#settings-owner-checkboxes, #settings-co-owner-checkboxes"
      );
      if (!host) return;
      const username = String(target.getAttribute("data-username") || "").trim();
      if (!username) return;
      this._settingsTouched = true;
      const isOwnerList = host.id === "settings-owner-checkboxes";
      const otherHost = root.getElementById(
        isOwnerList ? "settings-co-owner-checkboxes" : "settings-owner-checkboxes"
      );
      const other = otherHost?.querySelector(this._ownerRoleCheckboxSelector(username));
      if (target.checked && other instanceof HTMLInputElement) {
        other.checked = false;
      }
      this._syncOwnerRoleCheckboxLocks();
    };
    for (const id of ["settings-owner-checkboxes", "settings-co-owner-checkboxes"]) {
      root.getElementById(id)?.addEventListener("change", onRoleChange);
    }
  }

  _ownerRoleCheckboxSelector(username) {
    return `input[data-username="${CSS.escape(String(username || ""))}"]`;
  }

  _syncOwnerRoleCheckboxLocks() {
    const root = this._root();
    if (!root) return;
    const ownerHost = root.getElementById("settings-owner-checkboxes");
    const coHost = root.getElementById("settings-co-owner-checkboxes");
    if (!ownerHost || !coHost) return;
    // Once the home has its owner, the owner does not change.
    const owned = !this._homeHasNoOwner();
    for (const ownerInput of ownerHost.querySelectorAll("input[data-username]")) {
      if (!(ownerInput instanceof HTMLInputElement)) continue;
      const username = String(ownerInput.getAttribute("data-username") || "").trim();
      const coInput = coHost.querySelector(this._ownerRoleCheckboxSelector(username));
      ownerInput.disabled =
        owned || (coInput instanceof HTMLInputElement && coInput.checked);
    }
    for (const coInput of coHost.querySelectorAll("input[data-username]")) {
      if (!(coInput instanceof HTMLInputElement)) continue;
      const username = String(coInput.getAttribute("data-username") || "").trim();
      const ownerInput = ownerHost.querySelector(this._ownerRoleCheckboxSelector(username));
      coInput.disabled =
        ownerInput instanceof HTMLInputElement && ownerInput.checked;
    }
  }

  _collectOwnerRoleUsernamesText(hostId) {
    const root = this._root();
    const host = root?.getElementById(hostId);
    if (!host) return "";
    const names = [];
    for (const input of host.querySelectorAll("input[data-username]:checked")) {
      const username = String(input.getAttribute("data-username") || "").trim();
      if (username) names.push(username);
    }
    return names.join("\n");
  }

  _ownerRoleCandidates() {
    const d = this._dashboard;
    if (!d) return [];
    const ownerIds = new Set(
      (d.owners || [])
        .map((row) => String(row?.person_entity_id || "").trim().toLowerCase())
        .filter((pid) => pid.startsWith("person."))
    );
    const coOwnerIds = new Set(
      (d.co_owners || [])
        .map((row) => String(row?.person_entity_id || "").trim().toLowerCase())
        .filter((pid) => pid.startsWith("person."))
    );
    const byId = new Map();
    const merge = (row, patch = {}) => {
      const pid = String(row?.person_entity_id || "").trim().toLowerCase();
      if (!pid.startsWith("person.")) return;
      const username = String(row?.username || "").trim() || pid.split(".", 2)[1] || pid;
      const label =
        String(row?.friendly_name || row?.display_name || "").trim() || username;
      const prev = byId.get(pid) || {
        person_entity_id: pid,
        username,
        label,
        isOwner: false,
        isCoOwner: false,
      };
      byId.set(pid, {
        ...prev,
        ...patch,
        username: prev.username || username,
        label: prev.label || label,
        isOwner: Boolean(prev.isOwner || patch.isOwner || ownerIds.has(pid)),
        isCoOwner: Boolean(prev.isCoOwner || patch.isCoOwner || coOwnerIds.has(pid)),
      });
    };
    for (const row of d.owners || []) merge(row, { isOwner: true });
    for (const row of d.co_owners || []) merge(row, { isCoOwner: true });
    // Home Assistant users who can own the home (owner_candidates, the same
    // people the config flow offers). All of them while the home has no owner,
    // so one can be chosen here; otherwise only configured owners and
    // co-owners without a person, so saving does not drop them.
    const ownerNames = new Set((d.integration?.owner_usernames || []).map((u) => String(u).toLowerCase()));
    const coOwnerNames = new Set((d.integration?.co_owner_usernames || []).map((u) => String(u).toLowerCase()));
    const noOwner = this._homeHasNoOwner();
    for (const c of d.owner_candidates || []) {
      const username = String(c?.username || "").trim().toLowerCase();
      if (!username) continue;
      const isOwner = ownerNames.has(username);
      const isCoOwner = coOwnerNames.has(username);
      if (!noOwner && !isOwner && !isCoOwner) continue;
      const pid = String(c?.person_entity_id || "").trim().toLowerCase();
      const row = { username, friendly_name: c?.name || username };
      if (pid.startsWith("person.")) merge({ ...row, person_entity_id: pid }, { isOwner, isCoOwner });
      else if (!byId.has(`user:${username}`)) {
        byId.set(`user:${username}`, { person_entity_id: "", username, label: row.friendly_name, isOwner, isCoOwner });
      }
    }
    for (const row of d.invitations || []) {
      const userType = String(row?.user_type || "").toLowerCase();
      const username = String(row?.username || "").trim().toLowerCase();
      const guestSlot = /^guest\d+$/.test(username);
      if (userType === "resident" || (!userType && !guestSlot)) {
        merge(row);
      }
    }
    return Array.from(byId.values()).sort((a, b) =>
      a.label.localeCompare(b.label, undefined, { sensitivity: "base" })
    );
  }

  _renderOwnerRoleCheckboxes() {
    const root = this._root();
    if (!root) return;
    const ownerHost = root.getElementById("settings-owner-checkboxes");
    const coHost = root.getElementById("settings-co-owner-checkboxes");
    if (!ownerHost || !coHost) return;
    const candidates = this._ownerRoleCandidates();
    if (!candidates.length) {
      ownerHost.innerHTML = this._homeHasNoOwner()
        ? '<p class="empty">Nobody can own this home yet. The owner is a Home Assistant user who signs in with a username and password: in Home Assistant, open Settings, People, add a person with Allow login turned on, then Refresh on the People tab.</p>'
        : '<p class="empty">None</p>';
      coHost.innerHTML = '<p class="empty">None</p>';
      return;
    }
    // Ticks not saved yet stay through a redraw, like the rest of the form.
    const ticked = (host) =>
      new Map(
        this._settingsTouched
          ? [...host.querySelectorAll("input[data-username]")].map((el) => [
              el.getAttribute("data-username"),
              el.checked,
            ])
          : []
      );
    const ownerTicks = ticked(ownerHost);
    const coTicks = ticked(coHost);
    // One owner: a radio while the home has none, locked once it has one.
    const owned = !this._homeHasNoOwner();
    const ownerRows = candidates
      .map((row) => {
        const checked = (ownerTicks.get(row.username) ?? row.isOwner) ? "checked" : "";
        return `
          <label class="checkbox-row role-checkbox-row">
            <input type="radio" name="settings-owner" data-username="${this._esc(row.username)}" ${checked} ${owned ? "disabled" : ""} aria-label="${this._esc(row.label)}" />
            <span>${this._esc(row.label)} <span class="role-username">(${this._esc(row.username)})</span></span>
          </label>`;
      })
      .join("");
    const coRows = candidates
      .map((row) => {
        const checked = (coTicks.get(row.username) ?? row.isCoOwner) ? "checked" : "";
        return `
          <label class="checkbox-row role-checkbox-row">
            <input type="checkbox" data-username="${this._esc(row.username)}" ${checked} aria-label="${this._esc(row.label)}" />
            <span>${this._esc(row.label)} <span class="role-username">(${this._esc(row.username)})</span></span>
          </label>`;
      })
      .join("");
    ownerHost.innerHTML = ownerRows;
    coHost.innerHTML = coRows;
    this._syncOwnerRoleCheckboxLocks();
  }

  _syncSettingsForm() {
    const root = this._root();
    if (!root || this._settingsTouched) return;
    const integration = this._dashboard?.integration;
    if (!integration) return;
    const homeLabel = root.getElementById("settings-home-label");
    const residentSharing = root.getElementById("settings-resident-sharing");
    const lanSsids = root.getElementById("settings-lan-ssids");
    if (homeLabel) homeLabel.value = integration.home_label || "";
    if (residentSharing) {
      residentSharing.checked = Boolean(integration.resident_location_sharing_enabled);
    }
    const alarmEngine = root.getElementById("settings-alarm-engine");
    if (alarmEngine) {
      alarmEngine.checked = Boolean(integration.alarm_engine_enabled);
      // Someone else's Alarmo: turning Finest's on would take it over, and the
      // integration refuses it; say so here instead of after Save.
      const blocked =
        Boolean(integration.alarmo_installed_separately) && !integration.alarm_engine_enabled;
      alarmEngine.disabled = blocked;
      const note = root.getElementById("settings-alarm-conflict");
      if (note) note.hidden = !blocked;
      const whyFinest = root.getElementById("settings-alarm-why-finest");
      if (whyFinest) whyFinest.hidden = !blocked;
    }
    const calendarEntity = root.getElementById("settings-calendar-ha-entity");
    if (calendarEntity) {
      calendarEntity.checked = Boolean(integration.family_calendar_ha_entity);
    }
    const calendarEditing = root.getElementById("settings-calendar-ha-editing");
    if (calendarEditing) {
      calendarEditing.checked = Boolean(integration.family_calendar_ha_editing);
    }
    this._syncCalendarEditingLock();
    if (lanSsids) lanSsids.value = integration.lan_ssids_text || "";
    this._renderOwnerRoleCheckboxes();
  }

  _syncCalendarEditingLock() {
    const root = this._root();
    const shown = root?.getElementById("settings-calendar-ha-entity");
    const editing = root?.getElementById("settings-calendar-ha-editing");
    if (!shown || !editing) return;
    editing.disabled = !shown.checked;
    if (!shown.checked) editing.checked = false;
  }

  _emptyDashboardTemplateDraft() {
    return {
      dashboardSortMode: "room",
      homeAreaOrder: [],
      homeAreaIcons: {},
      deviceTypeOrder: [],
      mapCombineNearbyPins: true,
      tabEntities: { "0": [], "1": [], "2": [], "3": [], "4": [] },
      customSectionOrder: [],
      customSectionTitles: {},
      customSectionIcons: {},
      camerasCustomSectionOrder: [],
      camerasCustomSectionTitles: {},
      camerasCustomSectionIcons: {},
    };
  }

  _normalizeDashboardTemplateDraft(raw) {
    const base = this._emptyDashboardTemplateDraft();
    const src = raw && typeof raw === "object" ? raw : {};
    for (const key of Object.keys(base)) {
      if (!(key in src)) continue;
      if (key === "tabEntities" && src[key] && typeof src[key] === "object") {
        const out = { "0": [], "1": [], "2": [], "3": [], "4": [] };
        for (let i = 0; i < 5; i += 1) {
          const list = src[key][String(i)];
          if (!Array.isArray(list)) continue;
          out[String(i)] = list
            .map((item) => {
              if (!item || typeof item !== "object") return null;
              const entityId = String(item.entityId || "").trim().toLowerCase();
              if (!entityId || !entityId.includes(".")) return null;
              return {
                entityId,
                areaId: String(item.areaId || "").trim() || undefined,
                size: String(item.size || "").trim() || undefined,
                customSectionId: String(item.customSectionId || "").trim() || undefined,
              };
            })
            .filter(Boolean);
        }
        base[key] = out;
      } else if (Array.isArray(base[key])) {
        base[key] = Array.isArray(src[key]) ? [...src[key]] : [];
      } else if (base[key] && typeof base[key] === "object") {
        base[key] = src[key] && typeof src[key] === "object" ? { ...src[key] } : {};
      } else {
        base[key] = src[key];
      }
    }
    return base;
  }

  async _loadDashboardTemplate(force = false) {
    if (!this._hass || this._dashboardTemplateLoading) return;
    if (!force && this._dashboardTemplateDraft && this._dashboardTemplateSources) {
      this._renderDashboardTemplateView();
      return;
    }
    this._dashboardTemplateLoading = true;
    this._syncDashboardTemplateChrome();
    this._syncError();
    try {
      const [tpl, sources] = await Promise.all([
        this._call("finest_app/get_dashboard_template", {}),
        this._call("finest_app/list_dashboard_template_sources", { username: this._username() }),
      ]);
      this._dashboardTemplate = tpl || {};
      this._dashboardTemplateSources = sources || {};
      this._dashboardTemplateDraft = this._normalizeDashboardTemplateDraft(
        tpl?.template || {}
      );
      this._dashboardTemplatePreviewSortMode =
        String(this._dashboardTemplateDraft?.dashboardSortMode || "room").trim().toLowerCase() ===
        "device"
          ? "device"
          : "room";
      this._dashboardTemplateDirty = false;
      this._dashboardTemplateUndoStack = [];
      this._error = "";
    } catch (e) {
      this._error = String(e?.message || e);
      this._dashboardTemplate = null;
      this._dashboardTemplateSources = null;
      this._dashboardTemplateDraft = this._emptyDashboardTemplateDraft();
      this._dashboardTemplatePreviewSortMode = "room";
      this._dashboardTemplateUndoStack = [];
    } finally {
      this._dashboardTemplateLoading = false;
      this._syncDashboardTemplateChrome();
      this._syncError();
      if (this._mainTab === "dashboard") this._renderDashboardTemplateView();
    }
  }

  // A save under Devices drops only what the cards are drawn from. Unsaved
  // changes to the layout itself stay.
  async _loadDashboardTemplateSources() {
    if (!this._hass || this._dashboardTemplateLoading) return;
    this._dashboardTemplateLoading = true;
    this._syncDashboardTemplateChrome();
    try {
      this._dashboardTemplateSources =
        (await this._call("finest_app/list_dashboard_template_sources", {
          username: this._username(),
        })) || {};
    } catch (e) {
      // Not null: that would ask again on every redraw.
      this._dashboardTemplateSources = {};
      this._error = String(e?.message || e);
      this._syncError();
    } finally {
      this._dashboardTemplateLoading = false;
      this._syncDashboardTemplateChrome();
      if (this._mainTab === "dashboard") this._renderDashboardTemplateView();
    }
  }

  _syncDashboardTemplateChrome() {
    const root = this._root();
    if (!root) return;
    const loading = root.getElementById("dashboard-template-loading");
    if (loading) loading.hidden = !this._dashboardTemplateLoading;
    const saving = root.getElementById("dashboard-template-saving");
    if (saving) saving.hidden = !this._dashboardTemplateSaving;
    const panel = root.getElementById("dashboard-panel");
    const stickySave = panel?.querySelector(".related-sticky-save");
    const showSaveChrome = this._dashboardTemplateDirty || this._dashboardTemplateSaving;
    if (stickySave) stickySave.hidden = !showSaveChrome;
    if (panel) panel.classList.toggle("related-panel-dirty", showSaveChrome);
    const saveBtn = root.getElementById("save-dashboard-template");
    if (saveBtn) {
      saveBtn.disabled =
        this._dashboardTemplateLoading ||
        this._dashboardTemplateSaving ||
        !this._dashboardTemplateDirty;
    }
    const clearBtn = root.getElementById("clear-dashboard-template");
    if (clearBtn) {
      clearBtn.disabled = this._dashboardTemplateLoading || this._dashboardTemplateSaving;
    }
    const undoBtn = root.getElementById("undo-dashboard-template");
    if (undoBtn) {
      const canUndo =
        this._dashboardTemplateDirty &&
        Array.isArray(this._dashboardTemplateUndoStack) &&
        this._dashboardTemplateUndoStack.length > 0;
      undoBtn.hidden = !canUndo;
      undoBtn.disabled =
        this._dashboardTemplateLoading ||
        this._dashboardTemplateSaving ||
        !canUndo;
    }
  }

  _templateSortEntityRows(rows) {
    return [...rows].sort((a, b) => {
      const an = this._friendlyNameForEntity(a?.entity_id || "");
      const bn = this._friendlyNameForEntity(b?.entity_id || "");
      const byName = String(an || "").localeCompare(String(bn || ""));
      if (byName !== 0) return byName;
      return String(a?.entity_id || "").localeCompare(String(b?.entity_id || ""));
    });
  }

  _templateDeviceRows() {
    const rows = Array.isArray(this._dashboardTemplateSources?.device_rows)
      ? this._dashboardTemplateSources.device_rows
      : [];
    return [...rows].sort((a, b) => {
      const an = String(a?.name_by_user || a?.name || a?.id || "");
      const bn = String(b?.name_by_user || b?.name || b?.id || "");
      const byName = an.localeCompare(bn);
      if (byName !== 0) return byName;
      return String(a?.id || "").localeCompare(String(b?.id || ""));
    });
  }

  _templateDeviceEntityRows() {
    const rows = Array.isArray(this._dashboardTemplateSources?.device_entity_rows)
      ? this._dashboardTemplateSources.device_entity_rows
      : [];
    return this._templateSortEntityRows(rows);
  }

  _templateManualEntityRows() {
    const rows = Array.isArray(this._dashboardTemplateSources?.manual_entity_rows)
      ? this._dashboardTemplateSources.manual_entity_rows
      : [];
    return this._templateSortEntityRows(rows);
  }

  _templateAllowlistedAlarmEntityIds() {
    const allow = Array.isArray(this._dashboardTemplateSources?.related_entities_allowlist)
      ? this._dashboardTemplateSources.related_entities_allowlist
      : [];
    return allow
      .map((id) => String(id || "").trim().toLowerCase())
      .filter((id) => id.startsWith("alarm_control_panel."));
  }

  _templatePushHomeCard(homeList, seenEntityIds, entityId, sourceRow = null) {
    const id = String(entityId || "").trim().toLowerCase();
    if (!id || seenEntityIds.has(id)) return null;
    const card = this._templateCardForEntity(id, sourceRow);
    if (!card) return null;
    seenEntityIds.add(id);
    homeList.push(card);
    return card;
  }

  _templateAreaNameById(areaId) {
    const id = String(areaId || "").trim();
    if (!id) return "";
    const rows = Array.isArray(this._dashboardTemplateSources?.area_rows)
      ? this._dashboardTemplateSources.area_rows
      : [];
    const row = rows.find((r) => String(r?.id || "").trim() === id);
    return String(row?.name || "");
  }

  _templateDeviceSectionKeyForEntityId(entityId) {
    const id = String(entityId || "").trim().toLowerCase();
    if (!id || !id.includes(".")) return "other";
    const domain = id.split(".", 1)[0];
    if (domain === "lock" || domain === "alarm_control_panel") return "security";
    if (
      domain === "climate" ||
      domain === "fan" ||
      domain === "humidifier" ||
      domain === "water_heater"
    ) {
      return "climate";
    }
    if (
      domain === "sensor" &&
      /(power|energy|current|voltage|battery|consumption)/.test(id)
    ) {
      return "power";
    }
    return domain || "other";
  }

  _templateDeviceSectionLabel(sectionKey) {
    const key = String(sectionKey || "").trim().toLowerCase();
    const labels = {
      security: "Security",
      power: "Power",
      climate: "Climate",
      light: "Lights",
      switch: "Switches",
      cover: "Covers",
      sensor: "Sensors",
      binary_sensor: "Binary sensors",
      media_player: "Media players",
      camera: "Cameras",
      automation: "Automations",
      script: "Scripts",
      person: "People",
    };
    if (labels[key]) return labels[key];
    if (!key) return "Other";
    return `${key.charAt(0).toUpperCase()}${key.slice(1).replaceAll("_", " ")}`;
  }

  _templateSectionInsertIndex(tab, sectionMode, sectionKey) {
    const tabId = String(tab || "").trim();
    const mode = String(sectionMode || "").trim().toLowerCase();
    const key = String(sectionKey || "").trim();
    if (!tabId || !key || (mode !== "room" && mode !== "device")) return -1;
    const draft = this._dashboardTemplateDraft || this._emptyDashboardTemplateDraft();
    const previewCards = Array.isArray(draft?.tabEntities?.[tabId])
      ? draft.tabEntities[tabId]
      : [];
    const deviceEntityRows = this._templateDeviceEntityRows();
    const sourceAreaByEntity = new Map();
    for (const row of deviceEntityRows) {
      const id = String(row?.entity_id || "").trim().toLowerCase();
      if (!id) continue;
      const aid = String(row?.area_id || "").trim();
      if (aid) sourceAreaByEntity.set(id, aid);
    }
    const belongs = (entityId, item) => {
      const id = String(entityId || "").trim().toLowerCase();
      if (mode === "device") {
        return this._templateDeviceSectionKeyForEntityId(id) === key;
      }
      const areaId =
        String(item?.areaId || "").trim() || String(sourceAreaByEntity.get(id) || "").trim();
      return (areaId || "__unassigned__") === key;
    };
    for (let index = 0; index < previewCards.length; index += 1) {
      const item = previewCards[index];
      const entityId = String(item?.entityId || "").trim().toLowerCase();
      if (belongs(entityId, item)) return index;
    }
    return previewCards.length;
  }

  _templateInsertEntityToTabAt(entityId, tab, index) {
    const id = String(entityId || "").trim().toLowerCase();
    const tabId = String(tab || "").trim();
    const insertIndex = Number(index);
    if (!id || !id.includes(".") || !tabId || !Number.isFinite(insertIndex)) return false;
    const draft = this._dashboardTemplateDraft || this._emptyDashboardTemplateDraft();
    this._dashboardTemplateDraft = draft;
    const list = Array.isArray(draft?.tabEntities?.[tabId]) ? draft.tabEntities[tabId] : null;
    if (!list) return false;
    if (list.some((row) => String(row?.entityId || "").toLowerCase() === id)) return false;
    const source = this._templateDeviceEntityRows().find(
      (row) => String(row?.entity_id || "").toLowerCase() === id
    );
    const card = this._templateCardForEntity(id, source || null);
    if (!card) return false;
    this._pushDashboardTemplateUndo();
    const at = Math.max(0, Math.min(insertIndex, list.length));
    list.splice(at, 0, card);
    this._dashboardTemplateDirty = true;
    this._syncDashboardTemplateChrome();
    this._renderDashboardTemplateView();
    return true;
  }

  _stripTemplateCustomSections(draft) {
    if (!draft || typeof draft !== "object") return;
    draft.customSectionOrder = [];
    draft.customSectionTitles = {};
    draft.customSectionIcons = {};
    draft.camerasCustomSectionOrder = [];
    draft.camerasCustomSectionTitles = {};
    draft.camerasCustomSectionIcons = {};
    const te = draft.tabEntities;
    if (!te || typeof te !== "object") return;
    for (const tab of ["0", "1", "2", "3", "4"]) {
      const list = te[tab];
      if (!Array.isArray(list)) continue;
      for (const item of list) {
        if (!item || typeof item !== "object") continue;
        delete item.customSectionId;
      }
    }
  }

  _pushDashboardTemplateUndo() {
    const draft = this._normalizeDashboardTemplateDraft(
      this._dashboardTemplateDraft || this._emptyDashboardTemplateDraft()
    );
    const snapshot = {
      draft,
      dirty: Boolean(this._dashboardTemplateDirty),
      previewSortMode: String(this._dashboardTemplatePreviewSortMode || "room"),
      addSlot: this._dashboardTemplateAddSlot
        ? {
            tab: String(this._dashboardTemplateAddSlot.tab || ""),
            index: Number(this._dashboardTemplateAddSlot.index || 0),
            sectionMode: String(this._dashboardTemplateAddSlot.sectionMode || ""),
            sectionKey: String(this._dashboardTemplateAddSlot.sectionKey || ""),
          }
        : null,
    };
    this._dashboardTemplateUndoStack.push(snapshot);
    if (this._dashboardTemplateUndoStack.length > 80) {
      this._dashboardTemplateUndoStack.shift();
    }
  }

  _undoDashboardTemplateEdit() {
    if (!Array.isArray(this._dashboardTemplateUndoStack)) return;
    const prev = this._dashboardTemplateUndoStack.pop();
    if (!prev || typeof prev !== "object") return;
    this._dashboardTemplateDraft = this._normalizeDashboardTemplateDraft(prev.draft || {});
    this._dashboardTemplateDirty = Boolean(prev.dirty);
    this._dashboardTemplatePreviewSortMode =
      String(prev.previewSortMode || "room").toLowerCase() === "device" ? "device" : "room";
    this._dashboardTemplateAddSlot = prev.addSlot || null;
    this._syncDashboardTemplateChrome();
    this._renderDashboardTemplateView();
  }

  _templateNormalizedSectionOrder(sortMode) {
    const mode = String(sortMode || "").trim().toLowerCase();
    if (mode !== "room" && mode !== "device") return [];
    const draft = this._dashboardTemplateDraft || this._emptyDashboardTemplateDraft();
    const targetOrder = mode === "device" ? draft.deviceTypeOrder : draft.homeAreaOrder;
    const renderedOrder = Array.isArray(
      this._dashboardTemplateRenderedSectionOrderByMode?.[mode]
    )
      ? this._dashboardTemplateRenderedSectionOrderByMode[mode]
      : [];
    return (
      renderedOrder.length
        ? renderedOrder
        : (Array.isArray(targetOrder) ? targetOrder : []).map((v) => String(v || "").trim())
    )
      .map((v) => String(v || "").trim())
      .filter(Boolean);
  }

  _templateApplySectionOrder(sortMode, normalized) {
    const mode = String(sortMode || "").trim().toLowerCase();
    const order = normalized.map((v) => String(v || "").trim()).filter(Boolean);
    const draft = this._dashboardTemplateDraft || this._emptyDashboardTemplateDraft();
    this._dashboardTemplateDraft = draft;
    if (mode === "device") {
      draft.deviceTypeOrder = order;
    } else if (mode === "room") {
      draft.homeAreaOrder = order.filter((v) => v !== "__unassigned__");
    }
  }

  _templateMoveSectionToIndex(sortMode, sectionKey, toIndex, recordUndo = false) {
    const mode = String(sortMode || "").trim().toLowerCase();
    const key = String(sectionKey || "").trim();
    if (!key || (mode !== "room" && mode !== "device")) return false;
    if (mode === "room" && key === "__unassigned__") return false;
    const normalized = this._templateNormalizedSectionOrder(mode);
    const fromIndex = normalized.indexOf(key);
    if (fromIndex < 0) return false;
    let insertAt = Math.max(0, Math.min(Number(toIndex) || 0, normalized.length));
    if (fromIndex === insertAt || (fromIndex < insertAt && insertAt === fromIndex + 1)) {
      return false;
    }
    if (recordUndo) this._pushDashboardTemplateUndo();
    const [moved] = normalized.splice(fromIndex, 1);
    if (!moved) return false;
    if (fromIndex < insertAt) insertAt -= 1;
    insertAt = Math.max(0, Math.min(insertAt, normalized.length));
    normalized.splice(insertAt, 0, moved);
    this._templateApplySectionOrder(mode, normalized);
    this._dashboardTemplateDirty = true;
    return true;
  }

  _templateSectionDropIndexFromPoint(clientX, clientY, sortMode, sectionKey) {
    const box = this._root()?.getElementById("dashboard-template-root");
    if (!box) return null;
    const mode = String(sortMode || "").trim().toLowerCase();
    const key = String(sectionKey || "").trim();
    const sections = [
      ...box.querySelectorAll(`[data-template-section][data-template-section-mode="${mode}"]`),
    ];
    if (!sections.length) return 0;
    for (const section of sections) {
      const sectionKeyAttr = String(section.getAttribute("data-template-section-key") || "").trim();
      if (sectionKeyAttr === key) continue;
      const rect = section.getBoundingClientRect();
      if (
        clientX >= rect.left &&
        clientX <= rect.right &&
        clientY >= rect.top &&
        clientY <= rect.bottom
      ) {
        const idx = Number(section.getAttribute("data-template-section-index") || "-1");
        if (idx < 0) continue;
        const midY = rect.top + rect.height / 2;
        return clientY < midY ? idx : idx + 1;
      }
    }
    const order = this._templateNormalizedSectionOrder(mode);
    const currentIndex = order.indexOf(key);
    return currentIndex >= 0 ? currentIndex : null;
  }

  _clearTemplateSectionPointerDragChrome() {
    const box = this._root()?.getElementById("dashboard-template-root");
    if (!box) return;
    for (const section of box.querySelectorAll("[data-template-section]")) {
      section.classList.remove("is-dragging-source", "is-drop-target");
    }
  }

  _syncTemplateSectionPointerDragChrome() {
    const drag = this._dashboardTemplateSectionPointerDrag;
    const box = this._root()?.getElementById("dashboard-template-root");
    if (!drag || !box) return;
    const sectionKey = String(drag.sectionKey || "").trim();
    const mode = String(drag.sortMode || "").trim();
    for (const section of box.querySelectorAll("[data-template-section]")) {
      const key = String(section.getAttribute("data-template-section-key") || "").trim();
      const isSource = key === sectionKey;
      section.classList.toggle("is-dragging-source", isSource);
      section.classList.toggle(
        "is-drop-target",
        !isSource &&
          String(section.getAttribute("data-template-section-mode") || "") === mode &&
          Number(section.getAttribute("data-template-section-index") || "-1") === drag.hoverTargetIndex
      );
    }
    const ghostHost = this._root() || document.body;
    if (drag.ghost && drag.ghost.parentNode !== ghostHost) {
      ghostHost.appendChild(drag.ghost);
    }
  }

  _updateTemplateSectionDragGhost(clientX, clientY) {
    const drag = this._dashboardTemplateSectionPointerDrag;
    if (!drag?.ghost) return;
    drag.ghost.style.left = `${clientX - drag.offsetX}px`;
    drag.ghost.style.top = `${clientY - drag.offsetY}px`;
  }

  _onTemplateSectionPointerMove(ev) {
    const drag = this._dashboardTemplateSectionPointerDrag;
    if (!drag || ev.pointerId !== drag.pointerId) return;
    ev.preventDefault();
    this._updateTemplateSectionDragGhost(ev.clientX, ev.clientY);
    const box = this._root()?.getElementById("dashboard-template-root");
    let hoverTargetIndex = -1;
    if (box) {
      for (const section of box.querySelectorAll(
        `[data-template-section][data-template-section-mode="${drag.sortMode}"]`
      )) {
        const rect = section.getBoundingClientRect();
        const key = String(section.getAttribute("data-template-section-key") || "").trim();
        if (key === String(drag.sectionKey || "").trim()) continue;
        if (
          ev.clientX >= rect.left &&
          ev.clientX <= rect.right &&
          ev.clientY >= rect.top &&
          ev.clientY <= rect.bottom
        ) {
          hoverTargetIndex = Number(section.getAttribute("data-template-section-index") || "-1");
          break;
        }
      }
    }
    drag.hoverTargetIndex = hoverTargetIndex;
    const toIndex = this._templateSectionDropIndexFromPoint(
      ev.clientX,
      ev.clientY,
      drag.sortMode,
      drag.sectionKey
    );
    if (toIndex == null) {
      this._syncTemplateSectionPointerDragChrome();
      return;
    }
    const normalized = this._templateNormalizedSectionOrder(drag.sortMode);
    const fromIndex = normalized.indexOf(String(drag.sectionKey || "").trim());
    if (fromIndex < 0) {
      this._syncTemplateSectionPointerDragChrome();
      return;
    }
    let insertAt = Math.max(0, Math.min(Number(toIndex) || 0, normalized.length));
    const hoverIndex = Number(drag.hoverTargetIndex);
    if (
      fromIndex === insertAt ||
      (fromIndex < insertAt && insertAt === fromIndex + 1)
    ) {
      if (Number.isFinite(hoverIndex) && hoverIndex >= 0) {
        insertAt = fromIndex < hoverIndex ? hoverIndex + 1 : hoverIndex;
      }
      if (fromIndex === insertAt || (fromIndex < insertAt && insertAt === fromIndex + 1)) {
        this._syncTemplateSectionPointerDragChrome();
        return;
      }
    }
    if (this._templateMoveSectionToIndex(drag.sortMode, drag.sectionKey, insertAt, false)) {
      drag.moved = true;
      this._syncTemplateSectionDomOrder(drag.sortMode);
    }
    this._syncTemplateSectionPointerDragChrome();
  }

  _finishTemplateSectionPointerDrag(apply) {
    const drag = this._dashboardTemplateSectionPointerDrag;
    if (!drag) return;
    const win = this.ownerDocument.defaultView || window;
    if (this._dashboardTemplateSectionPointerMove) {
      win.removeEventListener("pointermove", this._dashboardTemplateSectionPointerMove);
    }
    if (this._dashboardTemplateSectionPointerUp) {
      win.removeEventListener("pointerup", this._dashboardTemplateSectionPointerUp);
    }
    if (this._dashboardTemplateSectionPointerCancel) {
      win.removeEventListener("pointercancel", this._dashboardTemplateSectionPointerCancel);
    }
    if (drag.ghost?.parentNode) drag.ghost.parentNode.removeChild(drag.ghost);
    if (!apply) {
      if (drag.moved) {
        this._undoDashboardTemplateEdit();
      } else if (drag.pushedUndo) {
        this._dashboardTemplateUndoStack.pop();
      }
    } else if (drag.moved) {
      this._syncDashboardTemplateChrome();
    }
    this._dashboardTemplateSectionPointerDrag = null;
    this._clearTemplateSectionPointerDragChrome();
    this._syncDashboardTemplateChrome();
    if (apply && drag.moved) this._renderDashboardTemplateView();
  }

  _onTemplateSectionPointerUp(ev) {
    const drag = this._dashboardTemplateSectionPointerDrag;
    if (!drag || ev.pointerId !== drag.pointerId) return;
    this._finishTemplateSectionPointerDrag(true);
  }

  _beginTemplateSectionPointerDrag(ev, section, handle) {
    if (this._dashboardTemplateSectionPointerDrag || this._dashboardTemplatePointerDrag) return;
    if (!(section instanceof Element) || !(handle instanceof Element)) return;
    const sortMode = String(section.getAttribute("data-template-section-mode") || "").trim();
    const sectionKey = String(section.getAttribute("data-template-section-key") || "").trim();
    const sectionIndex = Number(section.getAttribute("data-template-section-index") || "-1");
    const reorderable = String(section.getAttribute("data-template-section-reorderable") || "") === "1";
    if (!sortMode || !sectionKey || sectionIndex < 0 || !reorderable) return;
    this._pushDashboardTemplateUndo();
    const rect = handle.getBoundingClientRect();
    const ghost = section.cloneNode(true);
    ghost.classList.add("template-phone-section-drag-ghost");
    ghost.classList.remove("is-dragging-source", "is-drop-target");
    ghost.style.width = `${rect.width}px`;
    ghost.style.left = `${rect.left}px`;
    ghost.style.top = `${rect.top}px`;
    const ghostHost = this._root() || document.body;
    ghostHost.appendChild(ghost);
    const win = this.ownerDocument.defaultView || window;
    this._dashboardTemplateSectionPointerMove = (e) => this._onTemplateSectionPointerMove(e);
    this._dashboardTemplateSectionPointerUp = (e) => this._onTemplateSectionPointerUp(e);
    this._dashboardTemplateSectionPointerCancel = (e) => {
      if (e.pointerId === ev.pointerId) this._finishTemplateSectionPointerDrag(false);
    };
    win.addEventListener("pointermove", this._dashboardTemplateSectionPointerMove);
    win.addEventListener("pointerup", this._dashboardTemplateSectionPointerUp);
    win.addEventListener("pointercancel", this._dashboardTemplateSectionPointerCancel);
    this._dashboardTemplateSectionPointerDrag = {
      pointerId: ev.pointerId,
      sortMode,
      sectionKey,
      fromIndex: sectionIndex,
      hoverTargetIndex: -1,
      offsetX: ev.clientX - rect.left,
      offsetY: ev.clientY - rect.top,
      ghost,
      moved: false,
      pushedUndo: true,
    };
    try {
      handle.setPointerCapture(ev.pointerId);
    } catch {
      /* ignore */
    }
    section.classList.add("is-dragging-source");
    this._updateTemplateSectionDragGhost(ev.clientX, ev.clientY);
  }

  _templateCardSizeOrderForEntity(entityId) {
    const id = String(entityId || "").trim().toLowerCase();
    const domain = id.includes(".") ? id.split(".", 1)[0] : "";
    if (domain === "camera") {
      return ["camera", "cameraHalf", "wide", "threeQuarter", "half", "square", "mini"];
    }
    return ["wide", "threeQuarter", "half", "square", "mini"];
  }

  _templateNextCardSize(currentSize, entityId) {
    const order = this._templateCardSizeOrderForEntity(entityId);
    const cur = String(currentSize || "").trim();
    const idx = order.indexOf(cur);
    if (idx < 0) return order[0] || "wide";
    return order[(idx + 1) % order.length];
  }

  _templateCardSizeLabel(size) {
    const key = String(size || "").trim();
    const labels = {
      wide: "4x1",
      threeQuarter: "3x1",
      half: "2x1",
      square: "2x2",
      mini: "1x1",
      camera: "4x2",
      cameraHalf: "2x2",
    };
    return labels[key] || "4x1";
  }

  _templateTabEntityList(tab) {
    const tabId = String(tab || "").trim();
    const draft = this._dashboardTemplateDraft || this._emptyDashboardTemplateDraft();
    const list = draft?.tabEntities?.[tabId];
    return Array.isArray(list) ? list : null;
  }

  _templateSectionKeyForCardItem(entityId, item, previewSortMode, sourceAreaByEntity) {
    const id = String(entityId || "").trim().toLowerCase();
    if (previewSortMode === "device") {
      return this._templateDeviceSectionKeyForEntityId(id);
    }
    const areaId =
      String(item?.areaId || "").trim() || String(sourceAreaByEntity.get(id) || "").trim();
    return areaId || "__unassigned__";
  }

  _templateSectionGridForKey(box, previewSortMode, sectionKey) {
    if (!box) return null;
    const mode = String(previewSortMode || "").trim();
    const key = String(sectionKey || "").trim();
    for (const section of box.querySelectorAll(
      `[data-template-section][data-template-section-mode="${mode}"]`
    )) {
      if (String(section.getAttribute("data-template-section-key") || "").trim() !== key) {
        continue;
      }
      return section.querySelector(".template-phone-section-grid");
    }
    return null;
  }

  _syncTemplateCardDomOrder(tab) {
    const tabId = String(tab || "").trim();
    const list = this._templateTabEntityList(tabId);
    const box = this._root()?.getElementById("dashboard-template-root");
    if (!list || !box) return;
    const previewSortMode =
      String(this._dashboardTemplatePreviewSortMode || "room").trim().toLowerCase() === "device"
        ? "device"
        : "room";
    const sourceAreaByEntity = new Map();
    for (const row of this._templateDeviceEntityRows()) {
      const id = String(row?.entity_id || "").trim().toLowerCase();
      const aid = String(row?.area_id || "").trim();
      if (id && aid) sourceAreaByEntity.set(id, aid);
    }
    const cardById = new Map();
    for (const card of box.querySelectorAll(`[data-template-card][data-template-tab="${tabId}"]`)) {
      const id = String(card.getAttribute("data-template-entity-id") || "").trim().toLowerCase();
      if (id) cardById.set(id, card);
    }
    list.forEach((row, index) => {
      const id = String(row?.entityId || "").trim().toLowerCase();
      const card = cardById.get(id);
      if (!card) return;
      card.setAttribute("data-template-index", String(index));
      for (const control of card.querySelectorAll("[data-template-index]")) {
        control.setAttribute("data-template-index", String(index));
      }
    });
    const buckets = new Map();
    for (const row of list) {
      const id = String(row?.entityId || "").trim().toLowerCase();
      if (!id) continue;
      const sectionKey = this._templateSectionKeyForCardItem(
        id,
        row,
        previewSortMode,
        sourceAreaByEntity
      );
      if (!buckets.has(sectionKey)) buckets.set(sectionKey, []);
      buckets.get(sectionKey).push(id);
    }
    for (const [sectionKey, entityIds] of buckets) {
      const grid = this._templateSectionGridForKey(box, previewSortMode, sectionKey);
      if (!grid) continue;
      for (const id of entityIds) {
        const card = cardById.get(id);
        if (card) grid.appendChild(card);
      }
    }
  }

  _syncTemplateSectionDomOrder(sortMode) {
    const mode = String(sortMode || "").trim().toLowerCase();
    const box = this._root()?.getElementById("dashboard-template-root");
    if (!box) return;
    const order = this._templateNormalizedSectionOrder(mode);
    const screen = box.querySelector(".template-phone-screen");
    if (!screen) return;
    const byKey = new Map();
    for (const section of screen.querySelectorAll("[data-template-section]")) {
      const key = String(section.getAttribute("data-template-section-key") || "").trim();
      if (key) byKey.set(key, section);
    }
    order.forEach((key, index) => {
      const section = byKey.get(String(key || "").trim());
      if (!section) return;
      section.setAttribute("data-template-section-index", String(index));
      screen.appendChild(section);
    });
  }

  _templateMoveTabCardByEntityId(tab, entityId, toIndex, recordUndo = false) {
    const list = this._templateTabEntityList(tab);
    const id = String(entityId || "").trim().toLowerCase();
    if (!list || !id) return false;
    const fromIndex = list.findIndex(
      (row) => String(row?.entityId || "").trim().toLowerCase() === id
    );
    if (fromIndex < 0) return false;
    let insertAt = Math.max(0, Math.min(Number(toIndex) || 0, list.length));
    if (fromIndex === insertAt || (fromIndex < insertAt && insertAt === fromIndex + 1)) {
      return false;
    }
    if (recordUndo) this._pushDashboardTemplateUndo();
    const [moved] = list.splice(fromIndex, 1);
    if (!moved) return false;
    if (fromIndex < insertAt) insertAt -= 1;
    insertAt = Math.max(0, Math.min(insertAt, list.length));
    list.splice(insertAt, 0, moved);
    this._dashboardTemplateDirty = true;
    return true;
  }

  _templateCardDropIndexFromPoint(clientX, clientY, tab, entityId) {
    const box = this._root()?.getElementById("dashboard-template-root");
    if (!box) return null;
    const cards = [...box.querySelectorAll(`[data-template-card][data-template-tab="${tab}"]`)];
    if (!cards.length) return 0;
    const id = String(entityId || "").trim().toLowerCase();
    for (const card of cards) {
      const rect = card.getBoundingClientRect();
      const cardId = String(card.getAttribute("data-template-entity-id") || "").toLowerCase();
      if (cardId === id) continue;
      if (
        clientX >= rect.left &&
        clientX <= rect.right &&
        clientY >= rect.top &&
        clientY <= rect.bottom
      ) {
        const idx = Number(card.getAttribute("data-template-index") || "-1");
        if (idx < 0) continue;
        const midY = rect.top + rect.height / 2;
        return clientY < midY ? idx : idx + 1;
      }
    }
    const currentIndex = this._templateTabEntityList(tab)?.findIndex(
      (row) => String(row?.entityId || "").trim().toLowerCase() === id
    );
    return currentIndex != null && currentIndex >= 0 ? currentIndex : null;
  }

  _clearTemplateCardPointerDragChrome() {
    const box = this._root()?.getElementById("dashboard-template-root");
    if (!box) return;
    for (const card of box.querySelectorAll("[data-template-card]")) {
      card.classList.remove("is-dragging-source", "is-drop-target");
    }
  }

  _syncTemplateCardPointerDragChrome() {
    const drag = this._dashboardTemplatePointerDrag;
    const box = this._root()?.getElementById("dashboard-template-root");
    if (!drag || !box) return;
    const entityId = String(drag.entityId || "").trim().toLowerCase();
    for (const card of box.querySelectorAll("[data-template-card]")) {
      const cardId = String(card.getAttribute("data-template-entity-id") || "").toLowerCase();
      const isSource = cardId === entityId;
      card.classList.toggle("is-dragging-source", isSource);
      card.classList.toggle(
        "is-drop-target",
        !isSource && Number(card.getAttribute("data-template-index") || "-1") === drag.hoverTargetIndex
      );
    }
    const ghostHost = this._root() || document.body;
    if (drag.ghost && drag.ghost.parentNode !== ghostHost) {
      ghostHost.appendChild(drag.ghost);
    }
  }

  _updateTemplateCardDragGhost(clientX, clientY) {
    const drag = this._dashboardTemplatePointerDrag;
    if (!drag?.ghost) return;
    drag.ghost.style.left = `${clientX - drag.offsetX}px`;
    drag.ghost.style.top = `${clientY - drag.offsetY}px`;
  }

  _onTemplateCardPointerMove(ev) {
    const drag = this._dashboardTemplatePointerDrag;
    if (!drag || ev.pointerId !== drag.pointerId) return;
    ev.preventDefault();
    this._updateTemplateCardDragGhost(ev.clientX, ev.clientY);
    const box = this._root()?.getElementById("dashboard-template-root");
    let hoverTargetIndex = -1;
    if (box) {
      for (const card of box.querySelectorAll(`[data-template-card][data-template-tab="${drag.tab}"]`)) {
        const rect = card.getBoundingClientRect();
        const cardId = String(card.getAttribute("data-template-entity-id") || "").toLowerCase();
        if (cardId === String(drag.entityId || "").toLowerCase()) continue;
        if (
          ev.clientX >= rect.left &&
          ev.clientX <= rect.right &&
          ev.clientY >= rect.top &&
          ev.clientY <= rect.bottom
        ) {
          hoverTargetIndex = Number(card.getAttribute("data-template-index") || "-1");
          break;
        }
      }
    }
    drag.hoverTargetIndex = hoverTargetIndex;
    const toIndex = this._templateCardDropIndexFromPoint(
      ev.clientX,
      ev.clientY,
      drag.tab,
      drag.entityId
    );
    if (toIndex == null) {
      this._syncTemplateCardPointerDragChrome();
      return;
    }
    const list = this._templateTabEntityList(drag.tab);
    const fromIndex = Array.isArray(list)
      ? list.findIndex(
          (row) => String(row?.entityId || "").trim().toLowerCase() === String(drag.entityId || "")
        )
      : -1;
    if (fromIndex < 0) {
      this._syncTemplateCardPointerDragChrome();
      return;
    }
    let insertAt = Math.max(0, Math.min(Number(toIndex) || 0, list.length));
    const hoverIndex = Number(drag.hoverTargetIndex);
    if (
      fromIndex === insertAt ||
      (fromIndex < insertAt && insertAt === fromIndex + 1)
    ) {
      if (Number.isFinite(hoverIndex) && hoverIndex >= 0) {
        insertAt = fromIndex < hoverIndex ? hoverIndex + 1 : hoverIndex;
      }
      if (fromIndex === insertAt || (fromIndex < insertAt && insertAt === fromIndex + 1)) {
        this._syncTemplateCardPointerDragChrome();
        return;
      }
    }
    if (this._templateMoveTabCardByEntityId(drag.tab, drag.entityId, insertAt, false)) {
      drag.moved = true;
      this._syncTemplateCardDomOrder(drag.tab);
    }
    this._syncTemplateCardPointerDragChrome();
  }

  _finishTemplateCardPointerDrag(apply) {
    const drag = this._dashboardTemplatePointerDrag;
    if (!drag) return;
    const moved = Boolean(drag.moved);
    const win = this.ownerDocument.defaultView || window;
    if (this._dashboardTemplateCardPointerMove) {
      win.removeEventListener("pointermove", this._dashboardTemplateCardPointerMove);
    }
    if (this._dashboardTemplateCardPointerUp) {
      win.removeEventListener("pointerup", this._dashboardTemplateCardPointerUp);
    }
    if (this._dashboardTemplateCardPointerCancel) {
      win.removeEventListener("pointercancel", this._dashboardTemplateCardPointerCancel);
    }
    if (drag.ghost?.parentNode) drag.ghost.parentNode.removeChild(drag.ghost);
    if (!apply) {
      if (moved) {
        this._undoDashboardTemplateEdit();
      } else if (drag.pushedUndo) {
        this._dashboardTemplateUndoStack.pop();
      }
    } else if (moved) {
      this._syncDashboardTemplateChrome();
    }
    this._dashboardTemplatePointerDrag = null;
    this._clearTemplateCardPointerDragChrome();
    this._syncDashboardTemplateChrome();
    if (apply && moved) this._renderDashboardTemplateView();
  }

  _onTemplateCardPointerUp(ev) {
    const drag = this._dashboardTemplatePointerDrag;
    if (!drag || ev.pointerId !== drag.pointerId) return;
    this._finishTemplateCardPointerDrag(true);
  }

  _beginTemplateCardPointerDrag(ev, card) {
    if (this._dashboardTemplatePointerDrag) return;
    if (!(card instanceof Element)) return;
    const tab = String(card.getAttribute("data-template-tab") || "").trim();
    const entityId = String(card.getAttribute("data-template-entity-id") || "")
      .trim()
      .toLowerCase();
    const index = Number(card.getAttribute("data-template-index") || "-1");
    if (!tab || !entityId || index < 0) return;
    this._pushDashboardTemplateUndo();
    const rect = card.getBoundingClientRect();
    const ghost = card.cloneNode(true);
    ghost.classList.add("template-phone-card-drag-ghost");
    ghost.classList.remove("is-dragging-source", "is-drop-target");
    ghost.style.width = `${rect.width}px`;
    ghost.style.height = `${rect.height}px`;
    ghost.style.left = `${rect.left}px`;
    ghost.style.top = `${rect.top}px`;
    const ghostHost = this._root() || document.body;
    ghostHost.appendChild(ghost);
    const win = this.ownerDocument.defaultView || window;
    this._dashboardTemplateCardPointerMove = (e) => this._onTemplateCardPointerMove(e);
    this._dashboardTemplateCardPointerUp = (e) => this._onTemplateCardPointerUp(e);
    this._dashboardTemplateCardPointerCancel = (e) => {
      if (e.pointerId === ev.pointerId) this._finishTemplateCardPointerDrag(false);
    };
    win.addEventListener("pointermove", this._dashboardTemplateCardPointerMove);
    win.addEventListener("pointerup", this._dashboardTemplateCardPointerUp);
    win.addEventListener("pointercancel", this._dashboardTemplateCardPointerCancel);
    this._dashboardTemplatePointerDrag = {
      pointerId: ev.pointerId,
      tab,
      entityId,
      fromIndex: index,
      hoverTargetIndex: -1,
      offsetX: ev.clientX - rect.left,
      offsetY: ev.clientY - rect.top,
      ghost,
      moved: false,
      pushedUndo: true,
    };
    try {
      card.setPointerCapture(ev.pointerId);
    } catch {
      /* ignore */
    }
    card.classList.add("is-dragging-source");
    this._updateTemplateCardDragGhost(ev.clientX, ev.clientY);
  }

  _templateCardForEntity(entityId, sourceRow = null) {
    const id = String(entityId || "").trim().toLowerCase();
    if (!id || !id.includes(".")) return null;
    const domain = id.split(".", 1)[0];
    return {
      entityId: id,
      areaId: String(sourceRow?.area_id || "").trim() || undefined,
      size: domain === "camera" ? "camera" : "wide",
    };
  }

  _addTemplateEntityToTab(entityId, tab = "1") {
    const draft = this._dashboardTemplateDraft || this._emptyDashboardTemplateDraft();
    const list = Array.isArray(draft?.tabEntities?.[tab]) ? draft.tabEntities[tab] : null;
    if (!list) return;
    this._templateInsertEntityToTabAt(entityId, tab, list.length);
  }

  _prefillDashboardTemplateFromDevices() {
    const draft = this._dashboardTemplateDraft || this._emptyDashboardTemplateDraft();
    this._dashboardTemplateDraft = draft;
    if (this._templateCardCount() > 0) return;
    const deviceRows = this._templateDeviceRows();
    const deviceEntityRows = this._templateDeviceEntityRows();
    const manualEntityRows = this._templateManualEntityRows();
    if (!deviceRows.length && !manualEntityRows.length && !deviceEntityRows.length) {
      return;
    }
    const byDevice = new Map();
    for (const row of deviceEntityRows) {
      const did = String(row?.device_id || "").trim();
      if (!did) continue;
      if (!byDevice.has(did)) byDevice.set(did, []);
      byDevice.get(did).push(row);
    }
    const homeList = Array.isArray(draft?.tabEntities?.["1"]) ? draft.tabEntities["1"] : null;
    if (!homeList) return;
    const areaOrder = [];
    const seenArea = new Set();
    const seenEntityIds = new Set();
    const noteArea = (card) => {
      const areaId = String(card?.areaId || "").trim();
      if (areaId && !seenArea.has(areaId)) {
        seenArea.add(areaId);
        areaOrder.push(areaId);
      }
    };
    for (const device of deviceRows) {
      const did = String(device?.id || "").trim();
      const rows = this._templateSortEntityRows(byDevice.get(did) || []);
      const configuredPrimary = String(
        device?.primary_entity_id ||
          this._dashboardTemplateSources?.related_primary_entity_by_device_id?.[did] ||
          ""
      )
        .trim()
        .toLowerCase();
      const primaryRow =
        rows.find(
          (candidate) =>
            String(candidate?.entity_id || "").trim().toLowerCase() === configuredPrimary
        ) || rows[0];
      if (primaryRow) {
        const card = this._templatePushHomeCard(
          homeList,
          seenEntityIds,
          primaryRow.entity_id,
          primaryRow
        );
        if (card) noteArea(card);
      }
      // Always keep allowlisted alarm panels on the home Security section even
      // when another sibling (lock/sensor) is the device primary.
      for (const row of rows) {
        const entityId = String(row?.entity_id || "").trim().toLowerCase();
        if (!entityId.startsWith("alarm_control_panel.")) continue;
        const card = this._templatePushHomeCard(homeList, seenEntityIds, entityId, row);
        if (card) noteArea(card);
      }
    }
    for (const row of manualEntityRows) {
      const entityId = String(row?.entity_id || "").trim().toLowerCase();
      if (!entityId.startsWith("alarm_control_panel.")) continue;
      const card = this._templatePushHomeCard(homeList, seenEntityIds, entityId, row);
      if (card) noteArea(card);
    }
    for (const entityId of this._templateAllowlistedAlarmEntityIds()) {
      const source =
        deviceEntityRows.find(
          (row) => String(row?.entity_id || "").trim().toLowerCase() === entityId
        ) ||
        manualEntityRows.find(
          (row) => String(row?.entity_id || "").trim().toLowerCase() === entityId
        ) ||
        null;
      const card = this._templatePushHomeCard(homeList, seenEntityIds, entityId, source);
      if (card) noteArea(card);
    }
    draft.homeAreaOrder = areaOrder;
    this._dashboardTemplateDirty = true;
  }

  _ensureDashboardTemplateDelegatedEvents() {
    if (this._dashboardTemplateEventsBound) return;
    const box = this._root()?.getElementById("dashboard-template-root");
    if (!box) return;
    this._dashboardTemplateEventsBound = true;
    box.addEventListener("click", (ev) => {
      if (this._mainTab !== "dashboard") return;
      const target = ev.target;
      if (!(target instanceof Element)) return;
      const tabBtn = target.closest("[data-template-preview-tab]");
      if (tabBtn) {
        const tab = String(tabBtn.getAttribute("data-template-preview-tab") || "").trim();
        const visibleTabs = this._dashboardTemplateVisibleTabs();
        if (tab && visibleTabs.includes(tab)) {
          this._dashboardTemplatePreviewTab = tab;
          this._dashboardTemplateAddSlot = null;
          this._renderDashboardTemplateView();
        }
        return;
      }
      if (target.closest("[data-template-prefill='1']")) {
        this._pushDashboardTemplateUndo();
        this._prefillDashboardTemplateFromDevices();
        if (this._templateCardCount() === 0) {
          this._dashboardTemplateUndoStack.pop();
          this._error = "No devices are shown in the app yet. Choose them under Devices first.";
          this._syncError();
        }
        this._syncDashboardTemplateChrome();
        this._renderDashboardTemplateView();
        return;
      }
      const sectionPick = target.closest("[data-template-section-selectable='1']");
      if (
        sectionPick &&
        !target.closest(
          "button,select,input,textarea,a,[data-template-card],[data-template-section-drag]"
        )
      ) {
        const toTab = String(sectionPick.getAttribute("data-template-drop-tab") || "").trim();
        const toIndex = Number(sectionPick.getAttribute("data-template-drop-index") || "-1");
        const sectionMode = String(
          sectionPick.getAttribute("data-template-section-mode") || ""
        ).trim();
        const sectionKey = String(
          sectionPick.getAttribute("data-template-section-key") || ""
        ).trim();
        if (!toTab || !sectionMode || !sectionKey) return;
        const current = this._dashboardTemplateAddSlot;
        const alreadyOpen =
          current &&
          String(current.tab || "") === toTab &&
          String(current.sectionMode || "") === sectionMode &&
          String(current.sectionKey || "") === sectionKey;
        if (alreadyOpen) return;
        this._dashboardTemplateAddSlot = { tab: toTab, index: toIndex, sectionMode, sectionKey };
        this._renderDashboardTemplateView();
        return;
      }
      const addToSlotBtn = target.closest("[data-template-add-to-slot]");
      if (addToSlotBtn) {
        const entityId = String(addToSlotBtn.getAttribute("data-template-add-to-slot") || "")
          .trim()
          .toLowerCase();
        const addSlot = this._dashboardTemplateAddSlot;
        if (!entityId || !addSlot) return;
        const toTab = String(addSlot.tab || "").trim();
        const toIndex = this._templateSectionInsertIndex(
          toTab,
          addSlot.sectionMode,
          addSlot.sectionKey
        );
        if (!toTab || toIndex < 0) return;
        this._templateInsertEntityToTabAt(entityId, toTab, toIndex);
        return;
      }
      const sizeCycleBtn = target.closest("button[data-template-size-cycle]");
      if (sizeCycleBtn) {
        const tab = String(sizeCycleBtn.getAttribute("data-template-tab") || "");
        const index = Number(sizeCycleBtn.getAttribute("data-template-index") || "-1");
        const list = this._dashboardTemplateDraft?.tabEntities?.[tab];
        if (!Array.isArray(list) || index < 0 || index >= list.length) return;
        const row = list[index];
        if (!row || typeof row !== "object") return;
        this._pushDashboardTemplateUndo();
        row.size = this._templateNextCardSize(row.size, row.entityId);
        this._dashboardTemplateDirty = true;
        this._syncDashboardTemplateChrome();
        this._renderDashboardTemplateView();
        return;
      }
      const removeBtn = target.closest("button[data-template-remove]");
      if (removeBtn) {
        const tab = String(removeBtn.getAttribute("data-template-tab") || "");
        const index = Number(removeBtn.getAttribute("data-template-index") || "-1");
        const list = this._dashboardTemplateDraft?.tabEntities?.[tab];
        if (!Array.isArray(list) || index < 0 || index >= list.length) return;
        this._pushDashboardTemplateUndo();
        list.splice(index, 1);
        this._dashboardTemplateDirty = true;
        this._syncDashboardTemplateChrome();
        this._renderDashboardTemplateView();
        return;
      }
    });

    box.addEventListener("pointerdown", (ev) => {
      if (this._mainTab !== "dashboard") return;
      const target = ev.target;
      if (!(target instanceof Element)) return;
      if (target.closest("button,select,input,textarea,a")) return;
      const card = target.closest("[data-template-card]");
      if (card) {
        if (ev.button !== 0) return;
        ev.preventDefault();
        this._beginTemplateCardPointerDrag(ev, card);
        return;
      }
      const sectionHandle = target.closest("[data-template-section-drag]");
      if (sectionHandle) {
        if (ev.button !== 0) return;
        ev.preventDefault();
        const section = sectionHandle.closest("[data-template-section]");
        if (section) this._beginTemplateSectionPointerDrag(ev, section, sectionHandle);
      }
    });

    box.addEventListener("dragstart", (ev) => {
      if (this._mainTab !== "dashboard") return;
      const target = ev.target;
      if (!(target instanceof Element)) return;
      const palette = target.closest("[data-template-palette-entity]");
      if (palette) {
        const entityId = String(
          palette.getAttribute("data-template-palette-entity") || ""
        ).trim().toLowerCase();
        if (!entityId) return;
        this._dashboardTemplateDrag = { from: "palette", entityId };
        if (ev.dataTransfer) {
          ev.dataTransfer.effectAllowed = "copyMove";
          ev.dataTransfer.setData("text/plain", entityId);
        }
        return;
      }
      ev.preventDefault();
    });
    box.addEventListener("dragend", () => {
      this._dashboardTemplateDrag = null;
    });
    box.addEventListener("dragover", (ev) => {
      if (this._mainTab !== "dashboard") return;
      const target = ev.target;
      if (!(target instanceof Element)) return;
      const dropTarget =
        target.closest("[data-template-drop-tab]") || target.closest("[data-template-card]");
      if (!dropTarget) return;
      ev.preventDefault();
      if (ev.dataTransfer) ev.dataTransfer.dropEffect = "move";
    });
    box.addEventListener("drop", (ev) => {
      if (this._mainTab !== "dashboard") return;
      const target = ev.target;
      if (!(target instanceof Element)) return;
      const drop =
        target.closest("[data-template-drop-tab]") || target.closest("[data-template-card]");
      if (!drop) return;
      ev.preventDefault();
      let toTab = String(drop.getAttribute("data-template-drop-tab") || "").trim();
      let toIndex = Number(drop.getAttribute("data-template-drop-index") || "-1");
      if (!toTab && drop.hasAttribute("data-template-card")) {
        toTab = String(drop.getAttribute("data-template-tab") || "").trim();
      }
      if ((toIndex < 0 || Number.isNaN(toIndex)) && drop.hasAttribute("data-template-card")) {
        toIndex = Number(drop.getAttribute("data-template-index") || "-1");
      }
      if (!toTab || toIndex < 0) return;
      const drag = this._dashboardTemplateDrag;
      if (!drag) return;
      const draft = this._dashboardTemplateDraft || this._emptyDashboardTemplateDraft();
      this._dashboardTemplateDraft = draft;
      const targetList = draft?.tabEntities?.[toTab];
      if (!Array.isArray(targetList)) return;
      if (drag.from === "palette") {
        const source = this._templateDeviceEntityRows().find(
          (row) => String(row?.entity_id || "").toLowerCase() === drag.entityId
        );
        const card = this._templateCardForEntity(drag.entityId, source || null);
        if (!card) return;
        const existing = targetList.findIndex(
          (row) => String(row?.entityId || "").toLowerCase() === card.entityId
        );
        if (existing >= 0) return;
        this._pushDashboardTemplateUndo();
        const insertAt = Math.max(0, Math.min(toIndex, targetList.length));
        targetList.splice(insertAt, 0, card);
      } else {
        return;
      }
      this._dashboardTemplateDirty = true;
      this._syncDashboardTemplateChrome();
      this._renderDashboardTemplateView();
    });

    box.addEventListener("change", (ev) => {
      if (this._mainTab !== "dashboard") return;
      const target = ev.target;
      if (!(target instanceof Element)) return;
      const tab = String(target.getAttribute("data-template-tab") || "");
      const index = Number(target.getAttribute("data-template-index") || "-1");
      if (!tab || index < 0) return;
      const list = this._dashboardTemplateDraft?.tabEntities?.[tab];
      if (!Array.isArray(list) || index >= list.length) return;
      const row = list[index];
      if (!row || typeof row !== "object") return;
      this._pushDashboardTemplateUndo();
      if (target.hasAttribute("data-template-size")) {
        const next = String(target.value || "").trim();
        row.size = next || undefined;
      } else if (target.hasAttribute("data-template-area")) {
        const next = String(target.value || "").trim();
        row.areaId = next || undefined;
      }
      this._dashboardTemplateDirty = true;
      this._syncDashboardTemplateChrome();
      this._renderDashboardTemplateView();
    });
  }

  _templateCardCount() {
    const te = this._dashboardTemplateDraft?.tabEntities;
    if (!te || typeof te !== "object") return 0;
    let n = 0;
    for (const k of ["0", "1", "2", "3", "4"]) {
      const list = te[k];
      if (Array.isArray(list)) n += list.length;
    }
    return n;
  }

  _dashboardTemplateVisibleTabs() {
    // Mirror current app navigation: Cameras + Home.
    return ["0", "1"];
  }

  _renderDashboardTemplateView() {
    const root = this._root();
    const box = root?.getElementById("dashboard-template-root");
    if (!box) return;
    this._syncDashboardTemplateChrome();
    if (this._dashboardTemplateLoading) {
      box.innerHTML = '<p class="related-empty">Loading dashboard…</p>';
      return;
    }
    const draft = this._dashboardTemplateDraft || this._emptyDashboardTemplateDraft();
    this._dashboardTemplateDraft = draft;
    const visibleTabs = this._dashboardTemplateVisibleTabs();
    if (!visibleTabs.includes(this._dashboardTemplatePreviewTab)) {
      this._dashboardTemplatePreviewTab = "1";
    }
    const search = String(this._dashboardTemplateSearch || "").trim().toLowerCase();
    const deviceRows = this._templateDeviceRows();
    const deviceEntityRows = this._templateDeviceEntityRows();
    const previewSortMode =
      String(this._dashboardTemplatePreviewSortMode || draft.dashboardSortMode || "room")
        .trim()
        .toLowerCase() === "device"
        ? "device"
        : "room";
    this._dashboardTemplatePreviewSortMode = previewSortMode;
    const sortModeSelect = root?.getElementById("dashboard-template-sort-mode");
    if (sortModeSelect) sortModeSelect.value = previewSortMode;
    const sourceRows = deviceEntityRows.filter((row) => {
      if (!search) return true;
      const id = String(row?.entity_id || "").toLowerCase();
      const name = this._friendlyNameForEntity(id).toLowerCase();
      return id.includes(search) || name.includes(search);
    });
    const previewTab = this._dashboardTemplatePreviewTab;
    const esc = (s) => this._esc(s);
    const tabName = {
      "0": "Cameras",
      "1": "Home",
      "3": "Automations",
    };
    const previewCards = Array.isArray(draft?.tabEntities?.[previewTab])
      ? draft.tabEntities[previewTab]
      : [];
    const existingTabEntityIds = new Set(
      previewCards
        .map((item) => String(item?.entityId || "").trim().toLowerCase())
        .filter(Boolean)
    );
    const sourceAreaByEntity = new Map();
    for (const row of deviceEntityRows) {
      const id = String(row?.entity_id || "").trim().toLowerCase();
      if (!id) continue;
      const aid = String(row?.area_id || "").trim();
      if (!aid) continue;
      sourceAreaByEntity.set(id, aid);
    }
    let addSlot = this._dashboardTemplateAddSlot;
    if (
      addSlot &&
      (String(addSlot.tab || "") !== previewTab ||
        !String(addSlot.sectionMode || "").trim() ||
        !String(addSlot.sectionKey || "").trim())
    ) {
      addSlot = null;
      this._dashboardTemplateAddSlot = null;
    }
    let availableRows = sourceRows.filter(
      (row) => !existingTabEntityIds.has(String(row?.entity_id || "").trim().toLowerCase())
    );
    if (addSlot) {
      const slotMode = String(addSlot.sectionMode || "").trim().toLowerCase();
      const slotKey = String(addSlot.sectionKey || "").trim();
      if (slotMode === "room") {
        availableRows = availableRows.filter((row) => {
          const rowArea = String(row?.area_id || "").trim() || "__unassigned__";
          return rowArea === slotKey;
        });
      } else if (slotMode === "device") {
        availableRows = availableRows.filter((row) => {
          const entityId = String(row?.entity_id || "").trim().toLowerCase();
          const rowKey = this._templateDeviceSectionKeyForEntityId(entityId);
          return rowKey === slotKey;
        });
      }
    }
    const sectionMap = new Map();
    for (let index = 0; index < previewCards.length; index += 1) {
      const item = previewCards[index];
      const entityId = String(item?.entityId || "").trim().toLowerCase();
      const areaId =
        String(item?.areaId || "").trim() || String(sourceAreaByEntity.get(entityId) || "").trim();
      const roomName = areaId ? this._templateAreaNameById(areaId) : "";
      const deviceSectionKey = this._templateDeviceSectionKeyForEntityId(entityId);
      const sectionId =
        previewSortMode === "device"
          ? `device:${deviceSectionKey}`
          : `room:${areaId || "__unassigned__"}`;
      const sectionSortKey =
        previewSortMode === "device" ? deviceSectionKey : areaId || "__unassigned__";
      const sectionLabel =
        previewSortMode === "device"
          ? this._templateDeviceSectionLabel(deviceSectionKey)
          : roomName || "Unassigned";
      if (!sectionMap.has(sectionId)) {
        sectionMap.set(sectionId, {
          id: sectionId,
          sortKey: sectionSortKey,
          label: sectionLabel,
          cards: [],
        });
      }
      sectionMap.get(sectionId).cards.push({ item, index, entityId, areaId, roomName });
    }
    const orderedSections = [];
    if (previewSortMode === "device") {
      const remaining = new Map(sectionMap);
      const preferredOrder = Array.isArray(draft?.deviceTypeOrder) ? draft.deviceTypeOrder : [];
      for (const key of preferredOrder) {
        const section = remaining.get(`device:${String(key || "").trim()}`);
        if (!section) continue;
        orderedSections.push(section);
        remaining.delete(section.id);
      }
      const rest = [...remaining.values()].sort((a, b) =>
        String(a.label || "").localeCompare(String(b.label || ""))
      );
      orderedSections.push(...rest);
      this._dashboardTemplateRenderedSectionOrderByMode.device = orderedSections
        .map((s) => String(s?.sortKey || "").trim())
        .filter(Boolean);
    } else {
      const remaining = new Map(sectionMap);
      const preferredOrder = Array.isArray(draft?.homeAreaOrder) ? draft.homeAreaOrder : [];
      for (const key of preferredOrder) {
        const section = remaining.get(`room:${String(key || "").trim()}`);
        if (!section) continue;
        orderedSections.push(section);
        remaining.delete(section.id);
      }
      const rest = [...remaining.values()].sort((a, b) =>
        String(a.label || "").localeCompare(String(b.label || ""))
      );
      orderedSections.push(...rest);
      this._dashboardTemplateRenderedSectionOrderByMode.room = orderedSections
        .map((s) => String(s?.sortKey || "").trim())
        .filter(Boolean);
    }
    const phoneSections = orderedSections
      .map((section, sectionIndex) => {
        const isUnassignedRoom =
          previewSortMode === "room" && String(section.sortKey || "") === "__unassigned__";
        const canReorder = !isUnassignedRoom;
        const topInsertIndex =
          section.cards.length > 0 ? Number(section.cards[0]?.index || 0) : 0;
        const addHereOpen =
          addSlot &&
          String(addSlot.tab || "") === previewTab &&
          String(addSlot.sectionMode || "") === previewSortMode &&
          String(addSlot.sectionKey || "") === String(section.sortKey || "");
        const cards = section.cards
          .map(({ item, index, entityId }) => {
            const name = this._dashboardCardDisplayName(entityId, previewSortMode);
            const size = String(item?.size || "wide");
            return `
              <div class="template-phone-card" data-template-card="1" data-template-entity-id="${esc(entityId)}" data-template-tab="${esc(previewTab)}" data-template-index="${index}" data-size="${esc(size)}">
                <button type="button" class="template-phone-card-size-btn" data-template-size-cycle="1" data-template-tab="${esc(previewTab)}" data-template-index="${index}" title="Tap to change the card size">${esc(this._templateCardSizeLabel(size))}</button>
                <button type="button" class="template-phone-card-remove-btn" data-template-remove data-template-tab="${esc(previewTab)}" data-template-index="${index}">✕</button>
                <div class="template-phone-card-body">
                  <span class="related-icon-wrap related-icon-slot" data-entity-id="${esc(entityId)}"></span>
                  <span class="template-phone-card-title" title="${esc(entityId)}">${esc(name)}</span>
                </div>
              </div>
            `;
          })
          .join("");
        const sectionEndIndex =
          section.cards.length > 0
            ? Number(section.cards[section.cards.length - 1]?.index || 0) + 1
            : topInsertIndex;
        return `
          <div
            class="template-phone-section${addHereOpen ? " template-phone-section-active" : ""}"
            data-template-section="1"
            data-template-section-selectable="1"
            data-template-section-index="${sectionIndex}"
            data-template-section-reorderable="${canReorder ? "1" : "0"}"
            data-template-drop-tab="${esc(previewTab)}"
            data-template-drop-index="${topInsertIndex}"
            data-template-section-mode="${esc(previewSortMode)}"
            data-template-section-key="${esc(String(section.sortKey || ""))}"
          >
            <div class="template-phone-section-head-row">
              <div class="template-phone-section-head"${canReorder ? ' data-template-section-drag="1"' : ""}>${esc(section.label)}</div>
            </div>
            <div
              class="template-phone-section-grid"
              data-template-drop-tab="${esc(previewTab)}"
              data-template-drop-index="${sectionEndIndex}"
            >
              ${cards || ""}
            </div>
          </div>
        `;
      })
      .join("");
    const tabButtons = visibleTabs
      .map(
        (tab) => `
        <button
          type="button"
          class="template-tab-btn${previewTab === tab ? " active" : ""}"
          data-template-preview-tab="${esc(tab)}"
        >
          ${esc(tabName[tab])} (${esc(String(Array.isArray(draft?.tabEntities?.[tab]) ? draft.tabEntities[tab].length : 0))})
        </button>
      `
      )
      .join("");
    const deviceNameById = new Map(
      deviceRows.map((row) => [
        String(row?.id || "").trim(),
        String(row?.name_by_user || row?.name || row?.id || "").trim(),
      ])
    );
    const byDevice = new Map();
    for (const row of availableRows) {
      const did = String(row?.device_id || "").trim();
      if (!byDevice.has(did)) byDevice.set(did, []);
      byDevice.get(did).push(row);
    }
    const orderedDeviceIds = [...byDevice.keys()].sort((a, b) =>
      String(deviceNameById.get(a) || a || "Other").localeCompare(
        String(deviceNameById.get(b) || b || "Other")
      )
    );
    const pickerRows = orderedDeviceIds
      .map((did) => {
        const deviceLabel = String(deviceNameById.get(did) || did || "Other");
        const rows = this._templateSortEntityRows(byDevice.get(did) || []);
        const childRows = rows
          .map((row) => {
            const id = String(row?.entity_id || "");
            const fn = this._friendlyNameForEntity(id) || id;
            return `
              <div class="related-row template-picker-entity-row" data-template-add-to-slot="${esc(id)}"${addSlot ? "" : ' aria-disabled="true"'}>
                <span class="related-icon-wrap related-icon-slot" data-entity-id="${esc(id)}"></span>
                <span class="related-label-wrap">
                  <span class="related-primary">${esc(fn)}</span>
                  <span class="related-secondary">${esc(id)}</span>
                </span>
              </div>
            `;
          })
          .join("");
        return `
          <div class="related-row template-picker-device-row">
            <span class="related-label-wrap">
              <span class="related-primary">${esc(deviceLabel)}</span>
              <span class="related-secondary">${esc(`${rows.length} entities`)}</span>
            </span>
          </div>
          ${childRows}
        `;
      })
      .join("");

    box.innerHTML = `
      <section class="related-section">
        <div class="related-header">
          <span class="related-label-wrap">
            <span class="related-primary">Phone preview</span>
            <span class="related-secondary">Drag cards to reorder them. Tap a section to add cards from the list on the left.</span>
          </span>
        </div>
        <div class="template-tab-row">${tabButtons}</div>
        <div class="template-editor-layout">
          <section class="related-section template-entity-picker">
            <div class="related-header">
              <span class="related-label-wrap">
                <span class="related-primary">Available entities</span>
                <span class="related-secondary">Entities not yet on this tab.</span>
              </span>
            </div>
            <div class="related-list">
              ${
                addSlot
                  ? pickerRows || '<div class="related-empty">No more entities available for this tab.</div>'
                  : '<div class="related-empty">Tap a section in the phone preview to open this list.</div>'
              }
            </div>
          </section>
          <div class="template-phone">
            <div class="template-phone-notch"></div>
            <div class="template-phone-screen">
              ${
                phoneSections ||
                `<div class="related-empty">No cards yet.${
                  this._templateCardCount() > 0
                    ? ""
                    : '<br /><button type="button" class="primary" data-template-prefill="1">Start from your devices</button>'
                }</div>`
              }
            </div>
          </div>
        </div>
      </section>
    `;
    void this._ensureEntityRegistryCache();
    this._hydrateRelatedIconSlots(box);
  }

  async _saveDashboardTemplate() {
    if (!this._hass || this._dashboardTemplateSaving || !this._dashboardTemplateDirty) return;
    this._dashboardTemplateSaving = true;
    this._syncDashboardTemplateChrome();
    this._syncError();
    try {
      const draft = this._normalizeDashboardTemplateDraft(this._dashboardTemplateDraft || {});
      this._stripTemplateCustomSections(draft);
      const res = await this._call("finest_app/save_dashboard_template", {
        username: this._username(),
        template: draft,
      });
      this._dashboardTemplate = res || {};
      this._dashboardTemplateDraft = this._normalizeDashboardTemplateDraft(res?.template || {});
      this._dashboardTemplateDirty = false;
      this._error = "";
    } catch (e) {
      this._error = String(e?.message || e);
    } finally {
      this._dashboardTemplateSaving = false;
      this._syncDashboardTemplateChrome();
      this._syncError();
      if (this._mainTab === "dashboard") this._renderDashboardTemplateView();
    }
  }

  async _clearDashboardTemplate() {
    if (!this._hass || this._dashboardTemplateSaving) return;
    if (
      !confirm(
        "Clear the default dashboard? This removes all of its cards and cannot be undone."
      )
    ) {
      return;
    }
    this._dashboardTemplateSaving = true;
    this._syncDashboardTemplateChrome();
    this._syncError();
    try {
      await this._call("finest_app/clear_dashboard_template", {
        username: this._username(),
      });
      this._dashboardTemplate = { template: {}, has_template: false };
      this._dashboardTemplateDraft = this._emptyDashboardTemplateDraft();
      this._dashboardTemplatePreviewSortMode = "room";
      this._dashboardTemplateDirty = false;
      this._dashboardTemplateUndoStack = [];
      this._error = "";
    } catch (e) {
      this._error = String(e?.message || e);
    } finally {
      this._dashboardTemplateSaving = false;
      this._syncDashboardTemplateChrome();
      this._syncError();
      if (this._mainTab === "dashboard") this._renderDashboardTemplateView();
    }
  }

  async _saveSettings() {
    if (!this._hass || this._settingsSaving || !this._dashboard?.integration) return;
    const root = this._root();
    if (!root) return;
    const homeLabel = root.getElementById("settings-home-label");
    const residentSharing = root.getElementById("settings-resident-sharing");
    const lanSsids = root.getElementById("settings-lan-ssids");
    const label = homeLabel ? String(homeLabel.value || "").trim() : "";
    if (!label) {
      this._error = "Enter a home name.";
      this._syncError();
      return;
    }
    this._settingsSaving = true;
    const saving = root.getElementById("settings-saving");
    if (saving) saving.hidden = false;
    this._syncMainUi();
    try {
      const res = await this._call("finest_app/save_integration_admin_settings", {
        username: this._username(),
        home_label: label,
        resident_location_sharing_enabled: Boolean(residentSharing?.checked),
        alarm_engine_enabled: Boolean(
          root.getElementById("settings-alarm-engine")?.checked
        ),
        family_calendar_ha_entity: Boolean(
          root.getElementById("settings-calendar-ha-entity")?.checked
        ),
        family_calendar_ha_editing: Boolean(
          root.getElementById("settings-calendar-ha-editing")?.checked
        ),
        lan_ssids_text: lanSsids ? lanSsids.value : "",
        owner_usernames_text: this._collectOwnerRoleUsernamesText(
          "settings-owner-checkboxes"
        ),
        co_owner_usernames_text: this._collectOwnerRoleUsernamesText(
          "settings-co-owner-checkboxes"
        ),
      });
      if (this._dashboard) {
        this._dashboard.integration = res.integration;
        this._dashboard.home = {
          label: res.integration?.home_label || "",
          resident_location_sharing_enabled: Boolean(
            res.integration?.resident_location_sharing_enabled
          ),
        };
      }
      this._settingsTouched = false;
      this._error = "";
      await this._loadDashboard();
    } catch (e) {
      this._error = String(e?.message || e);
    } finally {
      this._settingsSaving = false;
      if (saving) saving.hidden = true;
      this._syncMainUi();
    }
  }

  async _loadPushCredentials(force = false) {
    if (!this._hass || this._pushCredentialsLoading) return;
    if (!force && this._pushCredentials) return;
    this._pushCredentialsLoading = true;
    this._pushCredentialsError = "";
    this._syncPushCredentialsChrome();
    try {
      const res = await this._call("finest_app/get_home_identity", {
        username: this._username(),
      });
      this._pushCredentials = res || null;
      this._pushCredentialsError = "";
      this._error = "";
      this._syncPushCredentialsStatus();
    } catch (e) {
      this._pushCredentials = null;
      this._pushCredentialsError = this._formatWsError
        ? this._formatWsError(e)
        : String(e?.message || e);
      this._error = this._pushCredentialsError;
      this._syncError();
    } finally {
      this._pushCredentialsLoading = false;
      this._syncPushCredentialsChrome();
    }
  }

  _relayReasonLabel(reason) {
    const labels = {
      home_unlinked: "Home not linked to a Finest account",
      trial_sign_in: "Free month paused until the owner signs in",
      no_entitlement: "No active Finest plan",
      home_over_limit: "More homes than the Finest account includes",
      device_over_limit: "More phones than Finest allows for this home",
      device_inactive: "A device is no longer active",
      trial_used: "This home already used its free month",
      attestation_failed: "A phone could not be verified as the Finest app",
      invalid_home_token: "This home needs to be connected to Finest again",
    };
    return labels[String(reason || "")] || String(reason || "");
  }

  _syncPushCredentialsStatus() {
    const root = this._root();
    if (!root) return;
    const el = root.getElementById("push-credentials-status");
    if (!el) return;
    if (this._pushCredentialsLoading && !this._pushCredentials) {
      this._fillStatusCard(el, {
        title: "Connection to Finest",
        badges: [["Loading…", "warn"]],
        tone: "warn",
      });
      return;
    }
    const status = this._pushCredentials;
    if (!status) {
      const detail = String(this._pushCredentialsError || "").trim();
      this._fillStatusCard(el, {
        title: "Connection to Finest",
        badges: [["Unavailable", "warn"]],
        note: detail
          ? detail
          : "Could not load the status. If you just updated Finest, reload this page.",
        tone: "warn",
      });
      return;
    }
    const badges = [];
    const notes = [];
    if (status.registered) {
      badges.push(["Connected", "on"]);
      badges.push([
        (status.install_mode || status.install_type) === "appliance" ? "Installed by Finest" : "Your own Home Assistant",
        "status-active",
      ]);
      notes.push(`Home ID ${String(status.home_id || "").slice(0, 8)}…`);
    } else {
      badges.push(["Not connected", "off"]);
      notes.push(
        status.last_error
          ? `Could not connect: ${status.last_error}`
          : "Not connected yet. Home Assistant keeps trying on its own.",
      );
    }
    const relay = status.relay || {};
    if (relay.reason) {
      badges.push(["Notifications paused", "warn"]);
      notes.push(`Reason: ${this._relayReasonLabel(relay.reason)}`);
    } else if (status.registered) {
      badges.push(["Notifications on", "on"]);
    }
    this._fillStatusCard(el, {
      title: "Connection to Finest",
      badges,
      note: notes.join(" · "),
      tone: status.registered && !relay.reason ? "ok" : "warn",
    });

    const msg = root.getElementById("push-credentials-message");
    if (msg) this._fillStatusCard(msg, { hidden: true });
  }

  _syncPushCredentialsChrome() {
    const root = this._root();
    if (!root) return;
    const busy = this._pushCredentialsBusy || this._pushCredentialsLoading;
    const btn = root.getElementById("refresh-push-credentials");
    if (btn) btn.disabled = busy;
    const loading = root.getElementById("push-credentials-loading");
    if (loading) loading.hidden = !this._pushCredentialsLoading;
    this._syncPushCredentialsStatus();
  }

  async _loadStatsSettings(force = false) {
    if (!this._hass || this._statsSettingsLoading) return;
    if (!force && this._statsSettings) return;
    if (!force && Date.now() < (this._statsSettingsRetryAt || 0)) return;
    this._statsSettingsLoading = true;
    this._syncStatsSettingsChrome();
    try {
      const res = await this._call("finest_app/get_stats_settings", {
        username: this._username(),
      });
      this._statsSettings = res || null;
      this._statsSettingsRetryAt = 0;
      this._error = "";
      this._renderHomeHead();
      if (!this._statsSettingsTouched) this._syncStatsSettingsForm();
    } catch (e) {
      this._error = String(e?.message || e);
      this._statsSettingsRetryAt = Date.now() + LOAD_RETRY_PAUSE_MS;
    } finally {
      this._statsSettingsLoading = false;
      this._syncStatsSettingsChrome();
      // The install type is known now: show or hide the Installer tab, and
      // land an installation opened without a page on it.
      this._applyInstallMode();
      if (this._onConnectionTabs()) {
        // Now that the install type is known, an installation's Access tab
        // gets its release list even if the first ask was skipped or lost.
        if (this._statsSettings && !this._isOwnHome()) {
          void this._loadIntegrationUpdates(false);
          // Self-hosted relay's settings: the tab may have opened before the
          // install type was known, when _primeMainTabData skipped them.
          if (!this._webrtcSettingsLoading) void this._loadWebRtcSettings(false);
        }
        this._renderActiveMainTab();
      }
    }
  }

  /**
   * True unless the integration says this is a Finest installation
   * (install_mode.py). Until the settings load, installer-only parts stay
   * hidden: most homes are set up by their owners.
   */
  // ---- Chip pickers -------------------------------------------------------
  // A <select multiple> wants Ctrl-click, which nobody finds. Each one marked
  // .chip-select is drawn as a row of toggle chips instead; the select stays,
  // hidden, as the one the form code reads and fills.

  _enhanceChipSelects(root) {
    for (const select of root.querySelectorAll("select.chip-select")) {
      if (select._finestChips) continue;
      const chips = document.createElement("div");
      chips.className = "chip-picker";
      select.after(chips);
      select.hidden = true;
      select._finestChips = chips;
      const draw = () => {
        const opts = Array.from(select.options);
        chips.innerHTML = opts.length
          ? opts
              .map(
                (o, i) =>
                  `<button type="button" class="chip ${o.selected ? "chip-on" : ""}" data-i="${i}" ${
                    select.disabled ? "disabled" : ""
                  } aria-pressed="${o.selected}">${this._esc(o.textContent || o.value)}</button>`
              )
              .join("")
          : `<span class="field-hint">None in this home yet.</span>`;
      };
      chips.addEventListener("click", (e) => {
        const btn = e.target.closest("button[data-i]");
        if (!btn || select.disabled) return;
        const opt = select.options[Number(btn.dataset.i)];
        if (!opt) return;
        opt.selected = !opt.selected;
        select.dispatchEvent(new Event("change", { bubbles: true }));
        draw();
      });
      new MutationObserver(draw).observe(select, {
        childList: true,
        subtree: true,
        attributes: true,
        attributeFilter: ["disabled", "selected"],
      });
      select.addEventListener("change", draw);
      select._finestChipsDraw = draw;
      draw();
    }
  }

  _redrawChipSelects() {
    const root = this._root();
    for (const select of root?.querySelectorAll("select.chip-select") || []) {
      select._finestChipsDraw?.();
    }
  }

  // ---- Home header -------------------------------------------------------

  async _loadHomeHead() {
    if (!this._hass || this._homeHeadLoading) return;
    this._homeHeadLoading = true;
    const quiet = (p) => p.catch(() => null);
    const [identity, services, caps] = await Promise.all([
      quiet(this._call("finest_app/get_home_identity", { username: this._username() })),
      quiet(this._call("finest_app/refresh_cloud_services")),
      quiet(this._call("finest_app/get_capabilities")),
    ]);
    this._homeIdentity = identity;
    this._cloudServices = services;
    this._integrationVersion = String(caps?.integration_version || "");
    this._homeHeadLoading = false;
    this._renderHomeHead();
    if (this._onConnectionTabs()) this._renderCameraRelay();
    // The Finest Remote card says whether the home is connected to Finest.
    if (this._finestRemote) this._renderFinestRemote();
  }

  _personName(row) {
    return String(row?.display_name || row?.friendly_name || row?.username || "").trim();
  }

  _renderHomeHead() {
    const root = this._root();
    if (!root) return;
    const esc = (s) => this._esc(s);
    const name = root.getElementById("home-head-name");
    const label =
      String(this._dashboard?.home?.label || this._dashboard?.integration?.home_label || "").trim();
    if (name) name.textContent = label || "Finest";
    const type = root.getElementById("home-head-type");
    if (type) {
      const known = Boolean(this._statsSettings);
      type.hidden = !known;
      if (known) {
        const installation = !this._isOwnHome();
        type.textContent = installation ? "Finest installation" : "Your own Home Assistant";
        type.title = installation
          ? "Set up by Finest. Remote access, updates and the camera relay are looked after for you."
          : "You set up this Home Assistant. Finest adds the app and its features; Home Assistant stays yours.";
        type.className = `home-chip ${installation ? "home-chip-installation" : "home-chip-own"}`;
      }
    }
    const meta = root.getElementById("home-head-meta");
    if (meta) {
      const parts = [];
      const owners = (this._dashboard?.owners || []).map((r) => this._personName(r)).filter(Boolean);
      const coOwners = (this._dashboard?.co_owners || []).map((r) => this._personName(r)).filter(Boolean);
      if (owners.length) {
        parts.push(`<span><span class="meta-label">${owners.length > 1 ? "Owners" : "Owner"}</span>${esc(owners.join(", "))}</span>`);
      } else if (this._homeHasNoOwner()) {
        parts.push(`<span class="meta-warn">No owner yet. Choose one under Who runs this home.</span>`);
      }
      if (coOwners.length) {
        parts.push(`<span><span class="meta-label">${coOwners.length > 1 ? "Co-owners" : "Co-owner"}</span>${esc(coOwners.join(", "))}</span>`);
      }
      const id = this._homeIdentity;
      if (id) {
        let account;
        // The integration hears whether the home is linked only from the
        // relay, when it refuses a push: "linked" is said only when its
        // answer shows an account (no plan, over the limit), and a home
        // nobody has pushed to yet is just connected.
        const reason = id.relay?.reason || "";
        if (!id.registered) account = `<span class="meta-warn">Not connected to Finest yet</span>`;
        else if (reason === "home_unlinked")
          account = `<span class="meta-warn">No Finest account yet: the owner signs in from the app</span>`;
        else if (reason === "no_entitlement" || reason === "home_over_limit")
          account = `<span><span class="meta-label">Finest account</span>linked</span>`;
        else account = `<span><span class="meta-label">Finest</span>connected</span>`;
        parts.push(account);
      }
      if (this._integrationVersion) {
        parts.push(`<span><span class="meta-label">Version</span>${esc(this._integrationVersion)}</span>`);
      }
      meta.innerHTML = parts.join("");
    }
    const services = root.getElementById("home-head-services");
    if (services) {
      const res = this._cloudServices;
      const on = new Set(Array.isArray(res?.services) ? res.services : []);
      const known = Boolean(res?.known);
      // A home with none of them (every own Home Assistant until the upcoming features
      // is sold) gets no row of greyed-out services.
      services.hidden = !known || on.size === 0;
      if (known) {
        const labels = [
          ["remote", "Remote access"],
          ["turn", "Camera relay"],
          ["voice", "Finest voice"],
        ];
        // Only what the home has: an installation runs its own camera relay,
        // so a greyed-out "Camera relay" here would say the opposite.
        const chip = (text) => `<span class="svc svc-on">✓ ${esc(text)}</span>`;
        const chips = labels
          .filter(([id]) => on.has(id))
          .map(([, text]) => chip(text))
          .join("");
        if (this._isOwnHome()) {
          // On an own home Finest Connect (Finest Direct and Finest Remote) is
          // here, not upcoming; the rest still is.
          const upcoming = labels
            .filter(([id]) => id !== "remote" && on.has(id))
            .map(([, text]) => chip(text))
            .join("");
          services.innerHTML = [
            on.has("remote")
              ? `<span class="svc-group"><span class="meta-label">Included</span>${chip("Finest Connect")}</span>`
              : "",
            upcoming
              ? `<span class="svc-group"><span class="meta-label">${esc("Upcoming features")}</span>${upcoming}</span>`
              : "",
          ].join("");
        } else {
          services.innerHTML = `<span class="meta-label">${esc("Included")}</span>${chips}`;
        }
      }
    }
  }

  // ---- Remote access, one button -----------------------------------------

  _accessState() {
    const core = String(this._accessSnapshot?.access_core || "").trim().toLowerCase();
    const addons = this._accessAddons || {};
    const traefik = addons.traefik || {};
    const state = String(traefik.state || "").toLowerCase();
    return {
      known: Boolean(this._accessSnapshot || this._accessAddons),
      supervised: addons.supervised !== false && traefik.error !== "not_supervised",
      address: this._accessCanStartTraefik(),
      core,
      installed: Boolean(traefik.installed),
      running: Boolean(traefik.running) || state === "started" || state === "running",
    };
  }

  _renderAccessSteps() {
    const root = this._root();
    if (!root || this._isOwnHome()) return;
    const st = this._accessState();
    const esc = (s) => this._esc(s);
    const summary = root.getElementById("access-summary");
    const steps = root.getElementById("access-steps");
    const setup = root.getElementById("access-setup");
    const done = st.address && st.installed && st.running;
    if (summary) {
      if (!st.known) {
        summary.innerHTML = `<span class="badge warn">Checking…</span>`;
      } else if (done && this._accessFinestRemote?.remote_mode === "off") {
        // The owner's choice (Remote tab, Remote access): nothing to set up.
        summary.innerHTML = `<span class="badge off">Off by the owner's choice</span> <span>The owner chose Off for remote access: Finest does not provide remote access for this home. If the owner has their own (Home Assistant Link, their own domain, Tailscale), the app keeps using it. There is nothing to forward on the router for Finest; the add-on keeps serving the home network.${
          this._accessFinestRemote.remote_mode_pending ? " Finest will be told as soon as it can be reached." : ""
        }</span>`;
      } else if (done && this._accessFinestRemote?.enabled) {
        const fr = this._accessFinestRemote;
        const away = /^[a-z0-9]{16,64}$/.test(st.core) ? `https://e-${st.core}.ui.nestfi.rs` : "";
        summary.innerHTML = `<span class="badge ${fr.serving ? "on" : "warn"}">${
          fr.serving ? "Working through Finest Remote" : "Finest Remote connecting"
        }</span> <span>The owner switched Finest Remote on: away from home the app reaches this home through Finest${
          away ? ` at <a href="${esc(away)}" target="_blank" rel="noopener noreferrer">${esc(away)}</a>` : ""
        }, the same address. No port forward or public address is needed while it is on; the add-on keeps serving the home network.${
          fr.direct_refused ? " The owner asked to be reached directly again, but this home has no public address, so it stays on." : ""
        }</span>`;
      } else if (done) {
        const away = /^[a-z0-9]{16,64}$/.test(st.core) ? `https://e-${st.core}.ui.nestfi.rs` : "";
        const pub = this._accessFinestRemote?.public_address;
        summary.innerHTML = `<span class="badge on">Working</span> <span>The app reaches this home from anywhere${
          away ? ` at <a href="${esc(away)}" target="_blank" rel="noopener noreferrer">${esc(away)}</a>` : ""
        }. Addresses and certificates renew on their own.${
          pub?.problem
            ? this._accessFinestRemote?.remote_mode
              ? " Finest sees no public address for this home, so a port forward may not reach it; the owner can choose Finest Remote under Remote access on the Remote tab."
              : " Finest sees no public address for this home, so a port forward may not reach it; the owner can choose Finest Remote under Remote access on the Remote tab."
            : ""
        }</span>`;
      } else if (!st.supervised) {
        summary.innerHTML = `<span class="badge warn">Needs setting up by hand</span> <span>This Home Assistant cannot install add-ons, so the remote access proxy has to be set up by hand.</span>`;
      } else {
        summary.innerHTML = `<span class="badge off">Not set up</span> <span>Finest gives this installation its own address and keeps its certificate up to date. One button does all of it.</span>`;
      }
    }
    if (steps) {
      const rows = [
        [st.address, "Address from Finest", "This installation's own name, given by Finest."],
        [st.installed, "Remote access add-on installed", "It answers the app and renews the certificate."],
        [st.running, "Add-on running", "It starts on its own after a restart."],
      ];
      steps.hidden = !st.known || done;
      steps.innerHTML = rows
        .map(
          ([ok, title, hint]) =>
            `<li class="${ok ? "step-done" : ""}"><span class="step-mark">${ok ? "✓" : ""}</span><span><strong>${esc(title)}</strong><br><span class="field-hint">${esc(hint)}</span></span></li>`
        )
        .join("");
    }
    if (setup) {
      setup.hidden = done || !st.supervised;
      const busy =
        Boolean(this._accessSettingUp) ||
        this._accessLoading ||
        this._accessEnsuring ||
        Boolean(this._accessRefetching) ||
        Boolean(this._accessStarting);
      setup.disabled = busy;
      setup.textContent = this._accessSettingUp
        ? "Setting up…"
        : st.address || st.installed
          ? "Finish setting up"
          : "Set up remote access";
    }
  }

  async _setupRemoteAccess() {
    if (!this._hass || this._accessSettingUp) return;
    this._accessSettingUp = true;
    this._renderAccessSteps();
    try {
      if (!this._accessState().address) await this._refetchNestfiAccess();
      if (!this._accessState().address) return;
      if (!this._accessState().installed) await this._ensureNestfiAddons();
      if (this._accessState().installed && !this._accessState().running) {
        await this._startNestfiAddon("traefik");
      }
      await this._loadNestfiAccess(true);
      if (this._accessState().running) {
        this._accessMessage = "";
        this._syncNestfiAccessChrome();
      }
    } finally {
      this._accessSettingUp = false;
      this._renderAccessSteps();
    }
  }

  // ---- Camera relay -------------------------------------------------------

  _bindCameraRelay(root) {
    root.getElementById("camera-relay-options")?.addEventListener("change", (e) => {
      const mode = e?.target?.value;
      // The Finest relay placeholder is disabled and never a choice.
      if (!mode || mode === CAMERA_RELAY_SOON) return;
      this._cameraRelayDraft = { ...(this._cameraRelayDraft || {}), mode };
      this._cameraRelayTouched = true;
      this._renderCameraRelay();
    });
    for (const [id, key] of [
      ["camera-relay-address", "address"],
      ["camera-relay-addon-username", "addonUsername"],
      ["camera-relay-addon-password", "addonPassword"],
      ["camera-relay-addon-min-port", "addonMinPort"],
      ["camera-relay-addon-max-port", "addonMaxPort"],
      ["camera-relay-addon-listening-ip", "addonListeningIp"],
      ["camera-relay-host", "host"],
      ["camera-relay-port", "port"],
      ["camera-relay-tls", "tls"],
      ["camera-relay-username", "username"],
      ["camera-relay-password", "password"],
    ]) {
      const el = root.getElementById(id);
      el?.addEventListener(el.type === "checkbox" ? "change" : "input", () => {
        const value = el.type === "checkbox" ? el.checked : el.value;
        this._cameraRelayDraft = { ...(this._cameraRelayDraft || {}), [key]: value };
        if (key === "tls" && el.checked) {
          const port = root.getElementById("camera-relay-port");
          if (port && (!port.value || port.value === "3478")) {
            port.value = "5349";
            this._cameraRelayDraft.port = "5349";
          }
        }
        this._cameraRelayTouched = true;
        if (key.startsWith("addon")) this._renderCameraRelayAddonForwards();
        this._syncCameraRelayChrome();
      });
    }
    root.getElementById("camera-relay-save")?.addEventListener("click", () => {
      void this._saveCameraRelay();
    });
    root.getElementById("camera-relay-restart")?.addEventListener("click", () => {
      void this._restartHomeAssistant("webrtc");
    });
    root.getElementById("packages-line-add")?.addEventListener("click", () => {
      void this._packagesLineAnswer("add");
    });
    root.getElementById("packages-line-self")?.addEventListener("click", () => {
      void this._packagesLineAnswer("self");
    });
    root.getElementById("packages-line-check")?.addEventListener("click", () => {
      void this._packagesLineAnswer("check");
    });
    root.getElementById("close-packages-line-modal")?.addEventListener("click", () => {
      this._closePackagesLine();
    });
  }

  async _loadCameraRelay(force = false) {
    if (!this._hass || this._cameraRelayLoading) return;
    if (!force && this._cameraRelay) return;
    this._cameraRelayLoading = true;
    try {
      this._cameraRelay = await this._call("finest_app/get_camera_relay");
      if (!this._cameraRelayTouched) this._cameraRelayDraft = null;
    } catch (e) {
      this._cameraRelayMessage = { tone: "fail", text: String(e?.message || e) };
    } finally {
      this._cameraRelayLoading = false;
      if (this._onConnectionTabs()) this._renderCameraRelay();
    }
  }

  /** The choice the panel shows. Every home gets the same four: "link"
   * (Home Assistant Link), "local" (Self-hosted relay: the Coturn add-on on this
   * machine, wire mode "auto" on an installation and "addon" on an own home),
   * "own" (External relay) and "none". "link" and "none" are both wire mode
   * "off"; they differ in Home Assistant Link's relay being on. */
  _cameraRelayMode() {
    const draft = this._cameraRelayDraft?.mode;
    if (draft && draft !== CAMERA_RELAY_SOON) return draft;
    const relay = this._cameraRelay || {};
    const mode = relay.mode || "off";
    if (mode === "auto" || mode === "addon") return "local";
    if (mode === "off") return relay.ha_cloud_relay && relay.ha_cloud_relay_enabled ? "link" : "none";
    return mode;
  }

  /** The wire mode for a panel choice (finest_app/save_camera_relay). */
  _cameraRelayWireMode(choice) {
    if (choice === "local") return this._cameraRelay?.installation ? "auto" : "addon";
    if (choice === "link" || choice === "none") return "off";
    return choice;
  }

  _renderCameraRelay() {
    const root = this._root();
    const box = root?.getElementById("camera-relay-options");
    if (!box) return;
    const relay = this._cameraRelay;
    const esc = (s) => this._esc(s);
    if (!relay) {
      box.innerHTML = `<p class="field-hint">Loading…</p>`;
      return;
    }
    const mode = this._cameraRelayMode();
    const installation = Boolean(relay.installation);
    // What the integration says (get_webrtc_turn_settings), the access
    // snapshot until that arrives: the same check the settings below use.
    const accessReady = this._webrtcCanConfigure();
    // The same choices on every home; one that cannot work here says why.
    const localReady = installation ? accessReady : Boolean(relay.addon_supported);
    const finestOffered = Boolean(relay.finest_available || relay.finest_service);
    const options = [
      // A placeholder for Finest's own relay, first and always disabled: it
      // has no wire mode, so it is never checked, never a draft and never
      // saved (CAMERA_RELAY_SOON, ignored by the change handler). A home that
      // has the service gets the real "finest" choice further down instead.
      ...(finestOffered
        ? []
        : [{ id: CAMERA_RELAY_SOON, title: "Finest relay", text: "Coming soon.", disabled: true }]),
      {
        id: "link",
        title: "Home Assistant Link",
        text: relay.ha_cloud_relay
          ? "Your Nabu Casa subscription includes a relay. Nothing to set up or forward."
          : "Comes with a Nabu Casa subscription. Sign in under Settings › Home Assistant Cloud first.",
        disabled: !relay.ha_cloud_relay && mode !== "link",
      },
      {
        id: "local",
        title: "Self-hosted relay",
        text: !localReady
          ? installation
            ? "The Coturn add-on on this machine. Set up remote access first; the relay takes its name from it."
            : "The Coturn add-on on this machine. Needs Home Assistant OS or a Supervised installation, which can run add-ons."
          : installation
            ? relay.finest_remote_proxy
              ? "The Coturn add-on on this machine. It needs this home's public address, so while Finest Remote is on it works at home only."
              : relay.finest_remote_off
                ? "The Coturn add-on on this machine. It uses this home's Finest address, so while remote access from Finest is off it works at home only."
                : "The Coturn add-on on this machine. Its settings are below."
            : "The Coturn add-on on this machine. You enter your home's public address and forward three ports on the router.",
        disabled: !localReady && mode !== "local",
      },
      {
        id: "own",
        title: "External relay",
        text: "A relay you run elsewhere or rent. You enter its address and sign-in below.",
      },
    ];
    // An upcoming service: offered only to a home that has it.
    if (finestOffered) {
      options.push({
        id: "finest",
        title: "Finest relay",
        text: relay.finest_available
          ? "One of the upcoming features. Nothing to set up, nothing to open on the router."
          : "One of your upcoming features. Coming soon: it switches on here when it starts.",
        badge: relay.finest_available ? "" : "Coming soon",
        disabled: !relay.finest_available,
      });
    }
    options.push({
      id: "none",
      title: "None",
      text: relay.ha_cloud_relay
        ? "No relay, Home Assistant Link's included. Video works wherever a direct connection does; elsewhere it will not load."
        : "Video works wherever a direct connection does; elsewhere it will not load.",
    });
    box.innerHTML = options
      .map(
        (o) => `
        <label class="choice ${mode === o.id ? "choice-on" : ""} ${o.disabled ? "choice-disabled" : ""}">
          <input type="radio" name="camera-relay-mode" value="${o.id}" ${mode === o.id ? "checked" : ""} ${o.disabled ? "disabled" : ""} />
          <span class="choice-body">
            <span class="choice-title">${esc(o.title)}${o.badge ? ` <span class="badge warn">${esc(o.badge)}</span>` : ""}</span>
            <span class="choice-text">${esc(o.text)}</span>
          </span>
        </label>`
      )
      .join("");
    const ha = root.getElementById("camera-relay-ha-cloud");
    if (ha) {
      // Shown only next to another choice: both relays reach the app then.
      const other =
        relay.ha_cloud_relay && relay.ha_cloud_relay_enabled && mode !== "link" && mode !== "none";
      ha.hidden = !other;
      ha.textContent = other
        ? "Home Assistant Link's relay stays on as well: the app uses whichever gets through."
        : "";
    }
    // Finest Remote on an installation: no public address for the relay
    // (camera_relay.async_public_view, finest_remote_proxy).
    const remote = root.getElementById("camera-relay-finest-remote");
    if (remote) {
      const proxy = Boolean(relay.finest_remote_proxy);
      // Off: Finest provides no remote access, so the relay's Finest name
      // is not reachable away from home; the owner's own access is theirs.
      const off = Boolean(relay.finest_remote_off) && !proxy;
      remote.hidden = !proxy && !off;
      if (off) {
        this._fillStatusCard(remote, {
          title: "Remote access from Finest is off",
          badges: relay.relay_reachable_away === false ? [["Not reachable away from home", "warn"]] : [],
          note: relay.relay_reachable_away === false
            ? "Finest does not provide remote access for this home, so this home's own relay, which uses its Finest address, works at home only: away from home live camera video through it does not load. Home Assistant Link and an External relay work from anywhere."
            : "Finest does not provide remote access for this home, so Self-hosted relay would work at home only. Home Assistant Link and an External relay work from anywhere.",
          tone: relay.relay_reachable_away === false ? "warn" : "",
        });
      }
      if (proxy) {
        this._fillStatusCard(remote, {
          title: "Finest Remote is on",
          badges: relay.relay_reachable_away === false ? [["Not reachable away from home", "warn"]] : [],
          note: relay.relay_reachable_away === false
            ? "This home is reached through Finest Remote, so it has no public address for its relay: live camera video works at home, and away from home it does not load. Nothing to forward on the router. It works again on its own when the home is reached directly."
            : "This home is reached through Finest Remote and has no public address, so Self-hosted relay would work at home only. Home Assistant Link and an External relay work from anywhere.",
          tone: relay.relay_reachable_away === false ? "warn" : "",
        });
      }
    }
    const own = root.getElementById("camera-relay-own");
    if (own) own.hidden = mode !== "own";
    const auto = root.getElementById("camera-relay-auto");
    if (auto) auto.hidden = !(installation && mode === "local");
    this._renderCameraRelayAddon(installation ? "" : mode);
    if (!this._cameraRelayTouched) {
      const o = relay.own || {};
      const set = (id, v) => {
        const el = root.getElementById(id);
        if (!el) return;
        if (el.type === "checkbox") el.checked = Boolean(v);
        else el.value = v ?? "";
      };
      set("camera-relay-host", o.host || "");
      set("camera-relay-port", o.host ? o.port : "");
      set("camera-relay-tls", o.tls);
      set("camera-relay-username", o.username || "");
      set("camera-relay-password", "");
      const pw = root.getElementById("camera-relay-password");
      if (pw) pw.placeholder = o.password_set ? "Saved. Leave blank to keep it" : "";
    }
    this._syncCameraRelayChrome();
  }

  /** "Relay on this Home Assistant": the address, the add-on and the router ports. */
  _renderCameraRelayAddon(mode) {
    const root = this._root();
    if (!root) return;
    const box = root.getElementById("camera-relay-addon");
    if (!box) return;
    box.hidden = mode !== "local";
    const addon = this._cameraRelay?.addon || {};
    const settings = addon.settings || {};
    if (!this._cameraRelayTouched) {
      const set = (id, value) => {
        const el = root.getElementById(id);
        if (el) el.value = value ?? "";
      };
      set("camera-relay-address", addon.address || "");
      // Only a username the owner chose; blank means picked automatically.
      set("camera-relay-addon-username", settings.username || "");
      set("camera-relay-addon-password", "");
      set("camera-relay-addon-min-port", settings.min_port ?? "");
      set("camera-relay-addon-max-port", settings.max_port ?? "");
      set("camera-relay-addon-listening-ip", settings.listening_ip || "");
    }
    const pw = root.getElementById("camera-relay-addon-password");
    if (pw) pw.placeholder = settings.password_set ? "Saved; type to change it" : "Made automatically";
    const lip = root.getElementById("camera-relay-addon-listening-ip");
    if (lip) {
      lip.placeholder = settings.detected_listening_ip
        ? `Found automatically: ${settings.detected_listening_ip}`
        : "Found automatically";
    }
    this._renderCameraRelayAddonForwards();
    const status = root.getElementById("camera-relay-addon-status");
    // Saved state only: before the first Save there is nothing to report.
    const saved = this._cameraRelay?.mode === "addon" && addon.coturn;
    if (!saved) {
      this._fillStatusCard(status, { hidden: true });
      return;
    }
    const c = addon.coturn;
    const state = c.running ? ["Running", "ok"] : c.installed ? ["Stopped", "fail"] : ["Not installed", "fail"];
    const meta = [
      addon.external_ip ? `${addon.address} → ${addon.external_ip}` : "",
      addon.listening_ip ? `this machine ${addon.listening_ip}` : "",
    ]
      .filter(Boolean)
      .join(" · ");
    this._fillStatusCard(status, {
      title: "Coturn add-on",
      badges: [state],
      meta,
      note: c.running
        ? "To check it, turn off Wi-Fi on your phone and open a camera on mobile data."
        : c.error || "Select Save to install and start it again, or start it in Settings › Add-ons.",
      tone: c.running ? "ok" : "fail",
    });
  }

  /** The router rules for the add-on relay, from what the fields say now,
   * so they can be set up before the first Save. */
  _cameraRelayAddonForwards() {
    const settings = this._cameraRelay?.addon?.settings;
    if (!settings) return [];
    const d = this._cameraRelayDraft || {};
    const pick = (key, saved) => {
      const v = key in d ? String(d[key] ?? "").trim() : "";
      return v || saved;
    };
    const target =
      pick("addonListeningIp", "addonListeningIp" in d ? "" : settings.listening_ip) ||
      settings.detected_listening_ip ||
      "this Home Assistant";
    const lo = Number(pick("addonMinPort", settings.min_port));
    const hi = Number(pick("addonMaxPort", settings.max_port));
    const port = settings.relay_port || 3478;
    const rows = [`UDP ${port} to ${target}`, `TCP ${port} to ${target}`];
    if (Number.isFinite(lo) && Number.isFinite(hi) && lo > 0 && hi >= lo) {
      rows.push(`UDP ${lo}–${hi} to ${target}`);
    }
    return rows;
  }

  _renderCameraRelayAddonForwards() {
    const root = this._root();
    if (!root) return;
    const forwards = root.getElementById("camera-relay-addon-forwards");
    const list = root.getElementById("camera-relay-addon-forwards-list");
    const rows = this._cameraRelayAddonForwards();
    if (list) {
      list.innerHTML = "";
      for (const row of rows) {
        const li = document.createElement("li");
        li.textContent = String(row);
        list.appendChild(li);
      }
    }
    if (forwards) forwards.hidden = !rows.length;
  }

  _syncCameraRelayChrome() {
    const root = this._root();
    if (!root) return;
    const save = root.getElementById("camera-relay-save");
    const busy = root.getElementById("camera-relay-busy");
    if (save) {
      save.hidden = !this._cameraRelayTouched;
      save.disabled = Boolean(this._cameraRelaySaving);
    }
    if (busy) {
      busy.hidden = !this._cameraRelaySaving;
      busy.textContent =
        this._cameraRelayMode() === "local"
          ? "Saving. Installing the Coturn add-on the first time can take a few minutes…"
          : "Saving…";
    }
    const restart = root.getElementById("camera-relay-restart");
    if (restart) restart.hidden = !this._cameraRelayRestart;
    const msg = root.getElementById("camera-relay-message");
    if (msg) {
      const m = this._cameraRelayMessage;
      this._fillStatusCard(msg, m ? { note: m.text, tone: m.tone } : { hidden: true });
    }
  }

  async _saveCameraRelay(packagesLine = null) {
    if (!this._hass || this._cameraRelaySaving) return;
    const d = this._cameraRelayDraft || {};
    const choice = this._cameraRelayMode();
    const mode = this._cameraRelayWireMode(choice);
    const payload = { mode };
    // Home Assistant Link and None differ only in Home Assistant Link's relay.
    if (choice === "link" || choice === "none") payload.ha_link = choice === "link";
    if (packagesLine === "add") payload.packages_line = "add";
    if (mode === "addon") {
      const addon = {};
      if ("address" in d) addon.address = String(d.address || "").trim();
      if ("addonUsername" in d) addon.username = String(d.addonUsername || "").trim();
      if (String(d.addonPassword || "").trim()) addon.password = String(d.addonPassword).trim();
      if ("addonMinPort" in d && String(d.addonMinPort || "").trim()) addon.min_port = Number(d.addonMinPort);
      if ("addonMaxPort" in d && String(d.addonMaxPort || "").trim()) addon.max_port = Number(d.addonMaxPort);
      if ("addonListeningIp" in d) addon.listening_ip = String(d.addonListeningIp || "").trim();
      if (Object.keys(addon).length) payload.addon = addon;
    }
    if (mode === "own") {
      const own = {};
      if ("host" in d) own.host = String(d.host || "");
      if ("port" in d && String(d.port || "").trim()) own.port = Number(d.port);
      if ("tls" in d) own.tls = Boolean(d.tls);
      if ("username" in d) own.username = String(d.username || "");
      if (String(d.password || "")) own.password = String(d.password);
      payload.own = own;
    }
    this._cameraRelaySaving = true;
    this._cameraRelayMessage = null;
    this._syncCameraRelayChrome();
    try {
      const res = await this._call("finest_app/save_camera_relay", payload);
      if (res?.needs_packages_line) {
        // Nothing was saved: Home Assistant only reads the relay file when
        // configuration.yaml loads the packages folder, and Finest asks
        // before it changes configuration.yaml.
        this._cameraRelay = res?.relay || this._cameraRelay;
        this._cameraRelayMessage = {
          tone: "warn",
          text: "Not saved yet: configuration.yaml needs one line first.",
        };
        this._askPackagesLine(res.packages_include, (line) => this._saveCameraRelay(line));
        return;
      }
      this._cameraRelay = res?.relay || this._cameraRelay;
      this._cameraRelayDraft = null;
      this._cameraRelayTouched = false;
      const errors = Array.isArray(res?.errors) ? res.errors.filter(Boolean) : [];
      this._cameraRelayRestart = Boolean(res?.core_restart_recommended);
      const added = Boolean(res?.packages_hook?.changed);
      const notes = [];
      if (added) notes.push("Finest added the packages line to configuration.yaml, marked “# added by Finest”.");
      if (res?.relay_file_emptied) {
        notes.push(
          "packages/finest_webrtc.yaml is now empty, so Home Assistant no longer hands the app the earlier relay."
        );
      }
      if (mode === "addon" && Array.isArray(res?.port_forwards) && res.port_forwards.length) {
        notes.push("Check that your router forwards the ports listed above.");
      }
      if (res?.coturn?.stopped_now) notes.push("The Coturn add-on was stopped.");
      if (res?.ha_link_changed) {
        notes.push(
          choice === "none"
            ? "Home Assistant Link's relay is off. Home Assistant Link itself keeps working."
            : "Home Assistant Link's relay is on again."
        );
      }
      this._cameraRelayMessage = errors.length
        ? { tone: "fail", text: `Saved, but: ${errors.join("; ")}` }
        : this._cameraRelayRestart
          ? { tone: "warn", text: ["Saved.", ...notes, "Restart Home Assistant so the app gets the new relay."].join(" ") }
          : { tone: "ok", text: ["Saved.", ...notes].join(" ") };
      if (!this._isOwnHome()) void this._loadWebRtcSettings(true);
    } catch (e) {
      this._cameraRelayMessage = { tone: "fail", text: String(e?.message || e) };
    } finally {
      this._cameraRelaySaving = false;
      this._renderCameraRelay();
    }
  }

  /** What Finest changed in Home Assistant, and its open notes (finest_app/get_ha_changes). */
  async _loadHaChanges() {
    if (!this._hass || this._haChangesLoading) return;
    this._haChangesLoading = true;
    try {
      this._haChanges = await this._call("finest_app/get_ha_changes");
    } catch (e) {
      this._haChanges = { error: String(e?.message || e), sections: [], notices: [] };
    } finally {
      this._haChangesLoading = false;
      this._renderHaChanges();
    }
  }

  /** Finest Remote, own homes only and the owner only
   *  (finest_app/get_remote_tunnel answers not_owner to anyone else). */
  async _loadFinestRemote(check = false) {
    if (!this._hass || this._finestRemoteLoading) return;
    this._finestRemoteLoading = true;
    try {
      // check: Check again; an own home in Finest Direct or Finest Remote
      // asks Finest now and knocks on its own Finest Direct port, and every
      // home in Finest Direct has Finest check it from outside.
      this._finestRemote = await this._call("finest_app/get_remote_tunnel", {
        username: this._username(),
        ...(check ? { check: true } : {}),
      });
      this._finestRemoteMessage = "";
    } catch (e) {
      const code = String(e?.code || "");
      if (code === "not_owner" || code === "own_home_only" || code === "unknown_command") {
        this._finestRemote = { hidden: true };
      } else {
        this._finestRemoteMessage = String(e?.message || e);
      }
    } finally {
      this._finestRemoteLoading = false;
      this._renderFinestRemote();
    }
  }

  /** Check again: asks Finest for this home's services and connection
   *  (finest_app/refresh_cloud_services, at most once a minute for the whole
   *  home), then reads the card's status. */
  async _checkFinestRemoteAgain() {
    if (!this._hass || this._finestRemoteChecking) return;
    this._finestRemoteChecking = true;
    this._finestRemoteActionMessage = "";
    this._renderFinestRemote();
    try {
      const quiet = (p) => p.catch(() => null);
      const [identity, services] = await Promise.all([
        quiet(this._call("finest_app/get_home_identity", { username: this._username() })),
        quiet(this._call("finest_app/refresh_cloud_services")),
      ]);
      if (identity) this._homeIdentity = identity;
      if (services) this._cloudServices = services;
      this._renderHomeHead();
    } finally {
      this._finestRemoteChecking = false;
    }
    await this._loadFinestRemote(true);
  }

  async _setFinestRemote(enabled) {
    if (this._finestRemoteSaving) return;
    this._finestRemoteSaving = true;
    this._finestRemoteMessage = "";
    this._finestRemoteActionMessage = "";
    this._renderFinestRemote();
    let reread = false;
    try {
      this._finestRemote = await this._call("finest_app/set_remote_tunnel", {
        username: this._username(),
        enabled: Boolean(enabled),
      });
    } catch (e) {
      // An installation with no public address stays on Finest Remote: the
      // status says so itself (direct_refused), so read it again.
      if (String(e?.code || "") === "no_public_address") reread = true;
      else this._finestRemoteMessage = String(e?.message || e);
    } finally {
      this._finestRemoteSaving = false;
      this._renderFinestRemote();
    }
    if (reread) await this._loadFinestRemote();
    this._reloadCameraRelayAfterRemoteChange();
  }

  /** The camera relay below Remote access says what the remote mode means for
   *  it (finest_remote_proxy, finest_remote_off): read it again after a change
   *  so the two on the Remote tab agree. */
  _reloadCameraRelayAfterRemoteChange() {
    if (this._mainTab === "relay") void this._loadCameraRelay(true);
  }

  /** Off, Finest Direct or Finest Remote (finest_app/set_remote_tunnel mode, owner
   *  only). Asks first when the change can cut people off; a refusal is said
   *  in the card and the status is read again (a refused choice may now be
   *  disabled, with its reason). */
  async _setFinestRemoteMode(mode) {
    const view = this._finestRemoteView;
    if (this._finestRemoteSaving || !view?.modes || mode === view.mode) return;
    const question = view.confirm?.[mode];
    if (question && !confirm(question)) {
      this._renderFinestRemote();
      return;
    }
    this._finestRemoteSaving = true;
    this._finestRemoteMessage = "";
    this._finestRemoteActionMessage = "";
    this._renderFinestRemote();
    let refused = "";
    this._finestRemoteRefusedUntil = "";
    try {
      this._finestRemote = await this._call("finest_app/set_remote_tunnel", {
        username: this._username(),
        mode,
      });
    } catch (e) {
      // Changed a moment ago (another admin, or before the card knew):
      // said by the choices with the time, not in the box.
      if (String(e?.code || "") === "cooldown" && e?.retry_at) {
        this._finestRemoteRefusedUntil = String(e.retry_at);
      }
      refused = String(e?.message || e);
    } finally {
      this._finestRemoteSaving = false;
      this._renderFinestRemote();
    }
    if (refused) {
      await this._loadFinestRemote();
      // A wait the card can show by the choices is not said again in the box.
      if (!this._finestRemoteView?.cooldown?.refused) this._finestRemoteMessage = refused;
      this._renderFinestRemote();
    }
    this._reloadCameraRelayAfterRemoteChange();
  }

  /** An own home's Finest Direct port (finest_app/set_remote_tunnel
   *  direct_port, owner only). A port in use or out of range is said in the
   *  card; the port that is open stays open. */
  async _setFinestRemotePort() {
    const root = this._root();
    const input = root?.getElementById("finest-remote-port-input");
    const port = Number.parseInt(String(input?.value || ""), 10);
    if (this._finestRemoteSaving || !Number.isInteger(port)) return;
    this._finestRemoteSaving = true;
    this._finestRemoteMessage = "";
    this._finestRemoteActionMessage = "";
    this._renderFinestRemote();
    let refused = "";
    try {
      this._finestRemote = await this._call("finest_app/set_remote_tunnel", {
        username: this._username(),
        direct_port: port,
      });
      this._finestRemotePortDraft = null;
    } catch (e) {
      refused = String(e?.message || e);
      this._finestRemotePortDraft = port;
    } finally {
      this._finestRemoteSaving = false;
      this._renderFinestRemote();
    }
    if (refused) {
      await this._loadFinestRemote();
      this._finestRemoteMessage = refused;
      this._renderFinestRemote();
    }
  }

  /** Home Assistant's own remote address: the Finest address, or back to
   *  the remembered one (finest_app/set_remote_tunnel_ha_url, owner only). */
  async _setFinestRemoteHaUrl() {
    const haUrl = this._finestRemoteView?.haUrl;
    if (this._finestRemoteSaving || !haUrl?.action) return;
    if (!confirm(haUrl.confirm)) return;
    this._finestRemoteSaving = true;
    this._finestRemoteActionMessage = "";
    this._renderFinestRemote();
    try {
      this._finestRemote = await this._call("finest_app/set_remote_tunnel_ha_url", {
        username: this._username(),
        action: haUrl.action,
      });
    } catch (e) {
      // Said next to the button; the status is read again below, so a
      // refusal (not_serving) does not leave the card saying Connected.
      this._finestRemoteActionMessage = String(e?.message || e);
    } finally {
      this._finestRemoteSaving = false;
    }
    await this._loadFinestRemote();
  }

  _renderFinestRemote() {
    const root = this._root();
    const section = root?.getElementById("finest-remote");
    if (!section) return;
    const view = finestRemoteView(
      this._finestRemote,
      (iso, kind) => finestRemoteWhen(iso, kind),
      { registered: this._homeIdentity ? this._homeIdentity.registered === true : undefined },
      { now: new Date(), refusedUntil: this._finestRemoteRefusedUntil || "" },
    );
    this._finestRemoteView = view;
    section.hidden = Boolean(view.hidden);
    if (section.hidden) {
      this._scheduleFinestRemoteRefresh(false);
      return;
    }
    const introOwn = root.getElementById("finest-remote-intro");
    if (introOwn) introOwn.hidden = Boolean(view.installation);
    const introInst = root.getElementById("finest-remote-intro-installation");
    if (introInst) introInst.hidden = !view.installation;
    const heading = root.getElementById("finest-remote-heading");
    if (heading) heading.textContent = view.heading;
    const esc = (s) => this._esc(s);
    const box = root.getElementById("finest-remote-enabled");
    if (box) {
      box.checked = view.checked;
      box.disabled = Boolean(this._finestRemoteSaving || view.switchDisabled);
    }
    // The switch, or the three choices (view.modes), never both.
    const switchRow = root.getElementById("finest-remote-switch");
    if (switchRow) switchRow.hidden = Boolean(view.modes);
    const modes = root.getElementById("finest-remote-modes");
    if (modes) {
      modes.hidden = !view.modes;
      modes.innerHTML = (view.modes || [])
        .map((o) => `
        <label class="choice ${o.checked ? "choice-on" : ""} ${o.disabled ? "choice-disabled" : ""}">
          <input type="radio" name="finest-remote-mode" value="${esc(o.id)}" ${o.checked ? "checked" : ""} ${o.disabled || this._finestRemoteSaving ? "disabled" : ""} />
          <span class="choice-body">
            <span class="choice-title">${esc(o.title)}</span>
            <span class="choice-text">${esc(o.text)}</span>${o.reason ? `
            <span class="choice-text choice-reason">${esc(o.reason)}</span>` : ""}
          </span>
        </label>`)
        .join("");
    }
    // Finest's wait between changes of mode, said by the choices: a plain
    // line, or an error when a change was just refused for it.
    const cooldown = view.modes ? view.cooldown : null;
    const modesNote = root.getElementById("finest-remote-modes-note");
    if (modesNote) {
      modesNote.hidden = !cooldown;
      modesNote.textContent = cooldown ? cooldown.line : "";
      modesNote.classList.toggle("finest-remote-error", Boolean(cooldown?.refused));
      if (cooldown?.refused) modesNote.setAttribute("role", "alert");
      else modesNote.removeAttribute("role");
    }
    if (!cooldown) this._finestRemoteRefusedUntil = "";
    const busy = root.getElementById("finest-remote-busy");
    if (busy) {
      busy.hidden = !(this._finestRemoteSaving || this._finestRemoteLoading || this._finestRemoteChecking);
    }
    const note = [view.card.note, this._finestRemoteMessage].filter(Boolean).join(" ");
    const status = root.getElementById("finest-remote-status");
    this._fillStatusCard(status, {
      ...view.card,
      note,
      tone: this._finestRemoteMessage ? "fail" : view.card.tone,
    });
    if (status) {
      // The address wraps after "e-<core>." if it must, never inside a
      // label (not after "e-" either): two unbreakable parts.
      const address = String(this._finestRemote?.address || "");
      const parts = /^(https:\/\/e-[a-z0-9]+\.)(.+)$/.exec(address);
      const withAddress = (text) => (parts
        ? esc(text).split(esc(address)).join(
          `<span class="finest-remote-address">${esc(parts[1])}</span><wbr><span class="finest-remote-address">${esc(parts[2])}</span>`)
        : esc(text));
      const meta = status.querySelector(".status-card-meta");
      if (meta) meta.innerHTML = withAddress(view.card.meta);
      const noteEl = status.querySelector(".status-card-note");
      if (noteEl) noteEl.innerHTML = withAddress(note);
      // Sites, the certificate and Home Assistant's own address are part of
      // the status, inside the box.
      const more = [];
      if (view.sites.length) {
        more.push(`<ul class="status-card-sites">${view.sites
          .map((site) => `<li title="${this._esc(site.title)}">${this._esc(site.text)}</li>`)
          .join("")}</ul>`);
      }
      if (view.forward) more.push(`<p class="status-card-note finest-remote-forward">${esc(view.forward)}</p>`);
      if (view.certificate) more.push(`<p class="status-card-note">${esc(view.certificate)}</p>`);
      if (view.haUrl?.line) more.push(`<p class="status-card-note">${esc(view.haUrl.line)}</p>`);
      status.insertAdjacentHTML("beforeend", more.join(""));
    }
    const action = root.getElementById("finest-remote-ha-url-action");
    if (action) {
      action.hidden = !view.haUrl?.action;
      action.textContent = view.haUrl?.button || "";
      action.disabled = Boolean(this._finestRemoteSaving);
    }
    const actionMessage = root.getElementById("finest-remote-ha-url-message");
    if (actionMessage) {
      actionMessage.hidden = !this._finestRemoteActionMessage;
      actionMessage.textContent = this._finestRemoteActionMessage || "";
    }
    // An own home's Finest Direct port, while Finest Direct is the choice.
    const portBox = root.getElementById("finest-remote-port");
    if (portBox) {
      portBox.hidden = !view.port;
      const input = root.getElementById("finest-remote-port-input");
      if (view.port && input) {
        input.min = String(view.port.min);
        input.max = String(view.port.max);
        // Not while the owner is typing in it.
        if (root.activeElement !== input) {
          input.value = String(this._finestRemotePortDraft ?? view.port.port);
        }
        input.disabled = Boolean(this._finestRemoteSaving);
      }
      const save = root.getElementById("finest-remote-port-save");
      if (save) save.disabled = Boolean(this._finestRemoteSaving);
      const hint = root.getElementById("finest-remote-port-hint");
      if (hint) hint.textContent = view.port ? view.port.hint : "";
    }
    // While it is on its way (certificate, first connection), look again;
    // while Finest waits between changes of mode, look again once it is
    // over, so the choices come back by themselves.
    const state = this._finestRemote?.state;
    const coming = ["starting", "issuing_certificate", "connecting", "cooldown"].includes(state);
    const waitMs = cooldown ? Math.max(1000, Date.parse(cooldown.until) - Date.now() + 1000) : 0;
    this._scheduleFinestRemoteRefresh(
      coming || Boolean(cooldown),
      coming && waitMs ? Math.min(10000, waitMs) : waitMs || 10000,
    );
  }

  _scheduleFinestRemoteRefresh(on, ms = 10000) {
    if (this._finestRemoteTimer) {
      clearTimeout(this._finestRemoteTimer);
      this._finestRemoteTimer = null;
    }
    if (!on || this._mainTab !== "relay") return;
    this._finestRemoteTimer = setTimeout(() => {
      this._finestRemoteTimer = null;
      if (this._mainTab === "relay") void this._loadFinestRemote();
    }, ms);
  }

  async _dismissHaNotice(noticeId) {
    if (!noticeId) return;
    try {
      await this._call("finest_app/dismiss_ha_notice", { notice_id: noticeId });
    } catch (e) {
      this._error = String(e?.message || e);
      this._syncError();
    }
    await this._loadHaChanges();
  }

  _haNoticeCard(n) {
    const esc = (v) => this._esc(v);
    const details = Array.isArray(n.details) && n.details.length
      ? `<ul>${n.details.map((d) => `<li>${esc(d)}</li>`).join("")}</ul>`
      : "";
    const restart = n.restart
      ? `<button type="button" class="primary" data-notice-action="restart" data-notice-id="${esc(n.id)}">Restart Home Assistant</button>`
      : "";
    return `
      <div class="ha-notice" role="status">
        <div class="ha-notice-title">${esc(n.title || "Finest")}</div>
        <div>${esc(n.message || "")}</div>
        ${details}
        <div class="toolbar">
          ${restart}
          <button type="button" data-notice-action="dismiss" data-notice-id="${esc(n.id)}">Dismiss</button>
        </div>
      </div>`;
  }

  _haChangeItems(items) {
    const esc = (v) => this._esc(v);
    return `<ul>${items
      .map((i) => {
        const extra = [
          i.detail ? `<div class="ha-change-detail">${esc(i.detail)}</div>` : "",
          i.why ? `<div class="ha-change-detail">Why: ${esc(i.why)}</div>` : "",
          i.undo ? `<div class="ha-change-detail">How to undo: ${esc(i.undo)}</div>` : "",
        ].join("");
        return `<li>${esc(i.label || "")}${extra}</li>`;
      })
      .join("")}</ul>`;
  }

  _renderHaChanges() {
    const root = this._root();
    if (!root) return;
    const data = this._haChanges || {};
    const esc = (v) => this._esc(v);
    const notices = Array.isArray(data.notices) ? data.notices : [];
    const home = root.getElementById("ha-notices");
    if (home) {
      const mine = notices.filter((n) => n.area !== "installer");
      home.hidden = !mine.length;
      home.innerHTML = mine.map((n) => this._haNoticeCard(n)).join("");
    }
    const installer = root.getElementById("installer-notices");
    if (installer) {
      installer.innerHTML = notices
        .filter((n) => n.area === "installer")
        .map((n) => this._haNoticeCard(n))
        .join("");
    }
    const sections = Array.isArray(data.sections) ? data.sections : [];
    const list = root.getElementById("ha-changes-root");
    if (list) {
      if (data.error) {
        list.innerHTML = `<p class="settings-note">${esc(data.error)}</p>`;
      } else {
        const filled = sections.filter((sec) => Array.isArray(sec.items) && sec.items.length);
        list.innerHTML = filled.length
          ? filled
              .map(
                (sec) => `
            <div class="ha-change-section">
              <h4>${esc(sec.title)}</h4>
              <p class="field-hint">Why: ${esc(sec.why)}<br />How to undo: ${esc(sec.undo)}</p>
              ${this._haChangeItems(sec.items)}
            </div>`
              )
              .join("")
          : `<p class="empty">Finest has not created or changed anything in this Home Assistant yet.</p>`;
      }
    }
    const core = root.getElementById("installer-core-changes");
    if (core) {
      const items = (sections.find((sec) => sec.id === "core")?.items || []).filter(
        (i) => i.label !== undefined
      );
      core.innerHTML = items.length
        ? this._haChangeItems(items)
        : `<p class="empty">Finest has not changed Home Assistant's own settings here.</p>`;
    }
  }

  /**
   * configuration.yaml has to load the packages folder before Home Assistant
   * reads the relay file. Finest never adds that line on its own: show the
   * exact line(s), then "Add it for me" (saved with packages_line "add") or
   * "I'll add it myself" (wait until Finest sees it, then save).
   */
  _askPackagesLine(include, retry) {
    const root = this._root();
    const modal = root?.getElementById("packages-line-modal");
    if (!modal) return;
    this._packagesLineRetry = retry;
    const lines = Array.isArray(include?.proposed_lines) ? include.proposed_lines : [];
    const pre = root.getElementById("packages-line-text");
    if (pre) pre.textContent = lines.join("\n");
    const waiting = root.getElementById("packages-line-waiting");
    if (waiting) {
      waiting.hidden = true;
      waiting.textContent =
        "Add the line to configuration.yaml and save the file, then press Check again. Finest saves the relay as soon as it sees it.";
    }
    root.getElementById("packages-line-check")?.toggleAttribute("hidden", true);
    root.getElementById("packages-line-self")?.toggleAttribute("hidden", false);
    modal.hidden = false;
  }

  _closePackagesLine() {
    const modal = this._root()?.getElementById("packages-line-modal");
    if (modal) modal.hidden = true;
  }

  async _packagesLineAnswer(answer) {
    const root = this._root();
    const retry = this._packagesLineRetry;
    if (answer === "add") {
      this._closePackagesLine();
      this._packagesLineRetry = null;
      if (retry) await retry("add");
      return;
    }
    if (answer === "self") {
      const waiting = root?.getElementById("packages-line-waiting");
      if (waiting) waiting.hidden = false;
      root?.getElementById("packages-line-check")?.toggleAttribute("hidden", false);
      root?.getElementById("packages-line-self")?.toggleAttribute("hidden", true);
      return;
    }
    if (answer === "check") {
      let present = false;
      try {
        const relay = await this._call("finest_app/get_camera_relay");
        present = Boolean(relay?.packages_include?.present);
      } catch (_) {
        present = false;
      }
      const waiting = root?.getElementById("packages-line-waiting");
      if (!present) {
        if (waiting) {
          waiting.hidden = false;
          waiting.textContent =
            "Finest does not see the line in configuration.yaml yet. Add it, save the file and press Check again.";
        }
        return;
      }
      this._closePackagesLine();
      this._packagesLineRetry = null;
      if (retry) await retry(null);
    }
  }

  _isOwnHome() {
    return this._statsSettings?.install_type !== "appliance";
  }

  /** Connection and Installer show parts of the same state. */
  _onConnectionTabs() {
    return this._mainTab === "relay" || this._mainTab === "installer";
  }

  /** Shows installer-only parts on Finest installations only. */
  _applyInstallMode() {
    const root = this._root();
    if (!root) return;
    if (!this._statsSettings && !this._statsSettingsLoading && this._hass) {
      void this._loadStatsSettings(false);
    }
    const ownHome = this._isOwnHome();
    const show = (id, on) => {
      const el = root.getElementById(id);
      if (el) el.hidden = !on;
    };
    // An own home has no Installer tab in the bar. An installer who needs to
    // enter a code opens /finest/installer, which then shows only that, so an
    // owner never comes across it by accident.
    show("main-tab-installer", !ownHome);
    root.getElementById("installer-panel")?.classList.toggle("own-home", ownHome);
    if (!ownHome && this._landedOnDefaultTab && this._mainTab === DEFAULT_MAIN_TAB) {
      // An installation opened without a page lands on Installer: the version
      // and connection are what an installer comes for on every visit.
      this._landedOnDefaultTab = false;
      this._setMainTab("installer", { replaceRoute: true });
    }
    show("installer-connection", true);
    show("own-home-installer-code", ownHome);
    show("stats-interval-row", !ownHome);
    show("test-stats-connection", true);
    show("backup-cloud-upload-row", !ownHome);
    show("backup-cloud-upload-hint", !ownHome);
    // The server address and connection code: on an installation they sit
    // with status reports in Installer tools; an own home sends no status
    // reports and gets only the code, at /finest/installer.
    const fields = root.getElementById("stats-installer-fields");
    const slot = ownHome
      ? root.getElementById("own-home-connection-slot")
      : root.getElementById("installer-connection-slot");
    if (fields && slot && fields.parentElement !== slot) slot.appendChild(fields);
  }

  _syncStatsSettingsForm() {
    const root = this._root();
    if (!root || this._statsSettingsTouched) return;
    const settings = this._statsSettings;
    if (!settings) return;
    const enabled = root.getElementById("stats-enabled");
    const url = root.getElementById("stats-backend-url");
    const token = root.getElementById("stats-home-token");
    const interval = root.getElementById("stats-report-interval");
    const hint = root.getElementById("stats-home-token-hint");
    if (enabled) enabled.checked = Boolean(settings.stats_enabled);
    const ownHome = settings.install_type === "customer"; // stored/wire value for an own home
    const enabledRow = root.getElementById("stats-enabled-row");
    if (enabledRow) enabledRow.hidden = ownHome;
    if (url) url.value = settings.stats_backend_url || "";
    if (token) {
      token.value = "";
      token.setAttribute("readonly", "");
      token.placeholder = settings.stats_home_token_set
        ? this._maskedTokenPreview(settings.stats_home_token_prefix)
        : "Paste the one-time code from Finest";
    }
    if (interval) {
      interval.value = String(settings.stats_report_interval_min || 60);
    }
    if (hint) {
      hint.textContent = settings.stats_home_token_set
        ? "A code is saved (partly shown above). Leave blank to keep it, or paste a new one to replace it."
        : "Paste the one-time connection code you received from Finest.";
    }
    const status = root.getElementById("stats-status-line");
    if (status && ownHome) {
      this._fillStatusCard(status, {
        title: "Finest connection",
        badges: settings.stats_home_token_set ? [["Connected", "on"]] : [["Not connected", "off"]],
        note: settings.stats_home_token_set
          ? ""
          : "Not connected yet. Home Assistant keeps trying on its own.",
        tone: settings.stats_home_token_set ? "ok" : "warn",
      });
    } else if (status) {
      if (settings.stats_configured) {
        this._fillStatusCard(status, {
          title: "Finest connection",
          badges: [["Set up", "on"], ["Reports on", "status-active"]],
          tone: "ok",
        });
      } else {
        const missing = [];
        if (!settings.stats_enabled) missing.push("turn on status reports");
        if (!settings.stats_home_token_set) missing.push("the connection code");
        this._fillStatusCard(status, {
          title: "Finest connection",
          badges: [["Not finished", "warn"]],
          note: missing.length
            ? `Still needed: ${missing.join(" and ")}.`
            : "Setup is not finished.",
          tone: "warn",
        });
      }
    }
    this._applyInstallMode();
  }

  _maskedTokenPreview(prefix) {
    const clean = String(prefix || "").trim();
    if (!clean) return "********-********-********";
    return `${clean.slice(0, 8).padEnd(8, "x")}-********-********`;
  }

  _syncStatsSettingsChrome() {
    const root = this._root();
    if (!root) return;
    const loading = root.getElementById("stats-settings-loading");
    const saving = root.getElementById("stats-settings-saving");
    const testing = root.getElementById("stats-settings-testing");
    const saveBtn = root.getElementById("save-stats-settings");
    const testBtn = root.getElementById("test-stats-connection");
    const busy =
      this._statsSettingsLoading || this._statsSettingsSaving || this._statsSettingsTesting;
    const showSave = this._statsSettingsTouched || this._statsSettingsSaving;
    if (loading) loading.hidden = !this._statsSettingsLoading;
    if (saving) saving.hidden = !this._statsSettingsSaving;
    if (testing) testing.hidden = !this._statsSettingsTesting;
    if (saveBtn) {
      saveBtn.hidden = !showSave;
      saveBtn.disabled = busy;
    }
    if (testBtn) testBtn.disabled = busy;
    this._syncStatsTestLine();
  }

  _syncStatsTestLine() {
    const root = this._root();
    if (!root) return;
    const line = root.getElementById("stats-test-line");
    if (!line) return;
    const result = this._statsTestResult;
    if (!result) {
      this._fillStatusCard(line, { hidden: true });
      return;
    }
    const url = String(result.backend_url || "").trim();
    const detail = String(result.message || "").trim();
    this._fillStatusCard(line, {
      title: "Connection test",
      badges: [[result.ok ? "Connected" : "Failed", result.ok ? "on" : "off"]],
      meta: url,
      note: detail,
      tone: result.ok ? "ok" : "fail",
    });
  }

  async _saveStatsSettings() {
    if (!this._hass || this._statsSettingsSaving) return;
    const root = this._root();
    if (!root) return;
    const enabled = root.getElementById("stats-enabled");
    const url = root.getElementById("stats-backend-url");
    const token = root.getElementById("stats-home-token");
    const interval = root.getElementById("stats-report-interval");
    this._statsSettingsSaving = true;
    this._syncStatsSettingsChrome();
    try {
      const defaultStatsUrl = "https://analytics.finest.rs";
      const payload = {
        username: this._username(),
        stats_enabled: Boolean(enabled?.checked),
        stats_backend_url: url
          ? String(url.value || defaultStatsUrl).trim()
          : defaultStatsUrl,
        stats_report_interval_min: interval
          ? Number.parseInt(String(interval.value || "60"), 10)
          : 60,
      };
      if (this._statsSettings?.install_type === "customer") {
        // Own homes send no status reports (stats_settings.telemetry_plan);
        // clear a consent an older version stored.
        payload.telemetry_basic = false;
        payload.telemetry_diagnostics = false;
      }
      const tokenValue = token ? String(token.value || "").trim() : "";
      if (tokenValue) payload.stats_home_token = tokenValue;
      const res = await this._call("finest_app/save_stats_settings", payload);
      this._statsSettings = res || null;
      this._statsSettingsTouched = false;
      if (token) token.value = "";
      this._syncStatsSettingsForm();
      this._integrationReleases = null;
      void this._loadIntegrationUpdates(true);
      this._error = "";
    } catch (e) {
      this._error = String(e?.message || e);
    } finally {
      this._statsSettingsSaving = false;
      this._syncStatsSettingsChrome();
      this._syncError();
    }
  }

  async _loadNestfiAccess(force = false) {
    if (!this._hass || this._accessLoading) return;
    if (!force && this._accessSnapshot) return;
    this._accessLoading = true;
    this._syncNestfiAccessChrome();
    try {
      const res = await this._call("finest_app/get_nestfi_access");
      this._accessSnapshot = res?.nestfi || null;
      this._accessAddons = res?.addons || null;
      // Finest Remote on this installation, read only (the switch is the owner's).
      this._accessFinestRemote = res?.finest_remote || null;
      this._accessFormDefaults = res?.form_defaults || {};
      this._accessCanStart =
        typeof res?.can_start_traefik === "boolean"
          ? res.can_start_traefik
          : typeof res?.access_ready === "boolean"
            ? res.access_ready
            : null;
      if (typeof this._accessCanStart === "boolean") {
        this._webrtcAccessReady = this._accessCanStart;
      }
      this._error = "";
      this._renderNestfiAddonStatus();
      this._renderAccessStatusView();
      this._syncWebRtcSettingsChrome();
      this._renderWebRtcCoturnStatus();
      this._renderWebRtcLanDnsStatus();
    } catch (e) {
      this._error = String(e?.message || e);
    } finally {
      this._accessLoading = false;
      this._syncNestfiAccessChrome();
      if (this._onConnectionTabs()) this._renderActiveMainTab();
    }
  }

  _renderAccessDerived() {
    const root = this._root();
    const line = root?.getElementById("access-derived");
    if (!line) return;
    const core = String(this._accessSnapshot?.access_core || "")
      .trim()
      .toLowerCase();
    if (!/^[a-z0-9]{16,64}$/.test(core)) {
      line.textContent = "";
      return;
    }
    const remote = `https://e-${core}.ui.nestfi.rs`;
    const local = `https://i-${core}.ui.nestfi.rs`;
    // AASA + DAL live only on the apex well-known host (nestfi-wellknown),
    // not on per-home e-/i- names — RP ID is ui.nestfi.rs for the same reason.
    const aasa = `https://ui.nestfi.rs/.well-known/apple-app-site-association`;
    const dal = `https://ui.nestfi.rs/.well-known/assetlinks.json`;
    const esc = (s) => this._esc(s);
    line.innerHTML = `
      <div><span class="access-url-label">Away</span><a href="${esc(remote)}" target="_blank" rel="noopener noreferrer">${esc(remote)}</a></div>
      <div><span class="access-url-label">At home</span><a href="${esc(local)}" target="_blank" rel="noopener noreferrer">${esc(local)}</a></div>
      <div><span class="access-url-label">iPhone</span><a href="${esc(aasa)}" target="_blank" rel="noopener noreferrer">${esc(aasa)}</a></div>
      <div><span class="access-url-label">Android</span><a href="${esc(dal)}" target="_blank" rel="noopener noreferrer">${esc(dal)}</a></div>
      <div class="field-hint" style="margin:4px 0 0">Passkey sign-in domain: ui.nestfi.rs</div>
    `;
  }

  _accessCanStartTraefik() {
    if (typeof this._accessCanStart === "boolean") return this._accessCanStart;
    const core = String(this._accessSnapshot?.access_core || "")
      .trim()
      .toLowerCase();
    const ready = Boolean(this._accessFormDefaults?.ready);
    return /^[a-z0-9]{16,64}$/.test(core) && ready;
  }

  _syncNestfiAccessChrome() {
    const root = this._root();
    if (!root) return;
    const loading = root.getElementById("access-loading");
    const saving = root.getElementById("access-saving");
    const busy =
      this._accessLoading ||
      this._accessEnsuring ||
      Boolean(this._accessRefetching) ||
      Boolean(this._accessStarting);
    if (loading) loading.hidden = !this._accessLoading;
    if (saving)
      saving.hidden = !(
        this._accessEnsuring ||
        this._accessStarting ||
        this._accessRefetching
      );
    for (const id of [
      "ensure-nestfi-addons",
      "refresh-nestfi-access",
      "refetch-nestfi-access",
    ]) {
      const btn = root.getElementById(id);
      if (btn) btn.disabled = busy;
    }
    const startBtn = root.getElementById("start-nestfi-traefik");
    if (startBtn) {
      const canStart = this._accessCanStartTraefik();
      startBtn.disabled = busy || !canStart;
      startBtn.title = canStart
        ? ""
        : "Get the remote access settings from Finest first.";
    }
    const msg = root.getElementById("access-message");
    if (msg) {
      if (this._accessMessage) {
        const isFail = Boolean(this._accessFailed);
        this._fillStatusCard(msg, {
          title: "Remote access",
          badges: [[isFail ? "Failed" : "OK", isFail ? "off" : "on"]],
          note: this._accessMessage,
          tone: isFail ? "fail" : "ok",
        });
      } else {
        this._fillStatusCard(msg, { hidden: true });
      }
    }
  }

  _fillStatusCard(el, { title = "", badges = [], meta = "", note = "", tone = "", hidden = false } = {}) {
    if (!el) return;
    el.hidden = Boolean(hidden);
    el.classList.add("status-card");
    el.classList.remove("tone-ok", "tone-warn", "tone-fail", "ok", "warn", "fail");
    if (tone) el.classList.add(`tone-${tone}`);
    if (hidden) {
      el.innerHTML = "";
      return;
    }
    const esc = (s) => this._esc(s);
    const badgeHtml = (badges || [])
      .filter((row) => row && row[0])
      .map(([text, cls]) => `<span class="badge ${cls || "warn"}">${esc(text)}</span>`)
      .join("");
    el.innerHTML = `
      <div class="status-card-head">
        ${title ? `<span class="status-card-title">${esc(title)}</span>` : ""}
        ${badgeHtml}
      </div>
      ${meta ? `<div class="status-card-meta">${esc(meta)}</div>` : ""}
      ${note ? `<p class="status-card-note">${esc(note)}</p>` : ""}`;
  }

  _renderNestfiAddonStatus() {
    const root = this._root();
    if (!root) return;
    const el = root.getElementById("access-traefik-status");
    if (!el) return;
    const row = (this._accessAddons || {}).traefik;
    if (!row) {
      this._fillStatusCard(el, {
        title: "Remote access add-on",
        badges: [["Unknown", "warn"]],
        tone: "warn",
      });
      return;
    }
    if (
      row.error === "not_supervised" ||
      (this._accessAddons && !this._accessAddons.supervised)
    ) {
      this._fillStatusCard(el, {
        title: "Remote access add-on",
        badges: [["Add-ons not available", "warn"]],
        note: "This Home Assistant cannot install add-ons, so the proxy (Traefik) has to be set up by hand.",
        tone: "warn",
      });
      return;
    }
    if (
      row.error === "slug_unresolved" ||
      (!row.installed && row.error === "slug_unresolved")
    ) {
      this._fillStatusCard(el, {
        title: "Remote access add-on",
        badges: [["Not in the add-on store", "warn"]],
        note: "The Finest add-on store is missing. Add https://github.com/finest-home/addons under Settings › Add-ons › Add-on store, then press Set up remote access.",
        tone: "warn",
      });
      return;
    }
    if (!row.installed) {
      this._fillStatusCard(el, {
        title: "Remote access add-on",
        badges: [["Not installed", "off"]],
        note: "Press Set up remote access.",
        tone: "warn",
      });
      return;
    }
    const state = String(row.state || (row.running ? "started" : "stopped")).toLowerCase();
    const running = state === "started" || state === "running" || Boolean(row.running);
    const boot = String(row.boot || "").toLowerCase();
    const badges = [["Installed", "on"]];
    badges.push([
      running ? "Running" : state === "stopped" ? "Stopped" : state || "Stopped",
      running ? "on" : "off",
    ]);
    if (boot) {
      badges.push([
        boot === "auto" ? "Starts automatically" : boot === "manual" ? "Starts manually" : `Start: ${boot}`,
        boot === "auto" ? "status-active" : "warn",
      ]);
    }
    this._fillStatusCard(el, {
      title: "Remote access add-on",
      badges,
      meta: row.slug || "",
      tone: running ? "ok" : "warn",
    });
  }

  _renderAccessStatusView() {
    this._syncAccessWanIpForm();
    this._syncAccessAndroidCertsForm();
    this._renderAccessDerived();
  }

  _syncAccessWanIpForm() {
    const root = this._root();
    const input = root?.getElementById("access-wan-ip");
    if (!input || this._accessWanIpTouched) return;
    input.value = String(this._accessSnapshot?.wan_ip || "");
  }

  _syncAccessAndroidCertsForm() {
    const root = this._root();
    if (!root || this._accessAndroidCertsTouched) {
      this._syncAccessAndroidCertsChrome();
      return;
    }
    const box = root.getElementById("access-include-debug-android-certs");
    const area = root.getElementById("access-android-sha256-certs");
    if (box) {
      box.checked = Boolean(this._accessSnapshot?.include_debug_android_certs);
    }
    if (area) {
      const certs = Array.isArray(this._accessSnapshot?.android_sha256_certs)
        ? this._accessSnapshot.android_sha256_certs
        : [];
      area.value = certs.join("\n");
    }
    this._syncAccessAndroidCertsChrome();
  }

  _syncAccessAndroidCertsChrome() {
    const root = this._root();
    if (!root) return;
    const saveBtn = root.getElementById("save-access-android-certs");
    const saving = root.getElementById("access-android-certs-saving");
    const busy = this._accessAndroidCertsSaving;
    if (saving) saving.hidden = !busy;
    if (saveBtn) {
      saveBtn.hidden = !this._accessAndroidCertsTouched;
      saveBtn.disabled = busy;
    }
    const box = root.getElementById("access-include-debug-android-certs");
    const area = root.getElementById("access-android-sha256-certs");
    if (box) box.disabled = busy;
    if (area) area.disabled = busy;
  }

  async _saveAccessAndroidCerts() {
    if (!this._hass || this._accessAndroidCertsSaving || !this._accessSnapshot) return;
    const root = this._root();
    const box = root?.getElementById("access-include-debug-android-certs");
    const area = root?.getElementById("access-android-sha256-certs");
    this._accessAndroidCertsSaving = true;
    this._syncAccessAndroidCertsChrome();
    try {
      const res = await this._call("finest_app/save_nestfi_android_certs", {
        include_debug_android_certs: Boolean(box?.checked),
        android_sha256_certs_text: String(area?.value || ""),
      });
      this._accessSnapshot = res?.nestfi || this._accessSnapshot;
      this._accessAndroidCertsTouched = false;
      this._syncAccessAndroidCertsForm();
      this._error = "";
    } catch (e) {
      this._error = String(e?.message || e);
    } finally {
      this._accessAndroidCertsSaving = false;
      this._syncAccessAndroidCertsChrome();
      this._syncError();
    }
  }

  _accessWanIpDraft() {
    const root = this._root();
    const input = root?.getElementById("access-wan-ip");
    return String(input?.value || "").trim();
  }

  async _ensureNestfiAddons() {
    if (!this._hass || this._accessEnsuring) return;
    this._accessEnsuring = true;
    this._accessMessage = "";
    this._accessFailed = false;
    this._syncNestfiAccessChrome();
    try {
      const res = await this._call("finest_app/ensure_nestfi_addons");
      this._accessFailed = !res?.ok;
      this._accessMessage = res?.ok
        ? "Remote access add-on installed."
        : `Install incomplete: ${res?.error || "unknown problem"}`;
      await this._loadNestfiAccess(true);
      this._error = "";
    } catch (e) {
      this._error = String(e?.message || e);
    } finally {
      this._accessEnsuring = false;
      this._syncNestfiAccessChrome();
    }
  }

  async _refetchNestfiAccess(confirmCoreChange = false) {
    if (!this._hass || this._accessRefetching) return;
    this._accessRefetching = true;
    this._accessMessage = "";
    this._accessFailed = false;
    this._syncNestfiAccessChrome();
    try {
      const res = await this._call("finest_app/refetch_nestfi_access", {
        wan_ip: this._accessWanIpDraft(),
        ...(confirmCoreChange ? { confirm_core_change: true } : {}),
      });
      // The backend handed back a core that is not the one this home runs.
      // Nothing has been applied; swapping it is an operator decision.
      if (res?.error === "core_changed") {
        const current = res?.current_core || "";
        const incoming = res?.incoming_core || res?.fetched?.core || "";
        this._accessFailed = true;
        this._accessMessage =
          res?.message ||
          "Finest sent a different remote access address for this home. Nothing was changed.";
        this._error = "";
        this._accessPendingCoreChange = confirm(
          "Finest has a different remote access address for this home.\n\n" +
            `Current: ${current}\n` +
            `New: ${incoming}\n\n` +
            "Using the new one changes this home's remote access addresses and " +
            "certificate. Every phone still using the old address stops " +
            "connecting until it is paired again.\n\n" +
            "Only continue if this home was set up again on purpose. Use the new address?"
        );
        return;
      }
      if (!res?.ok && !res?.fetched?.core) {
        this._accessFailed = true;
        this._accessMessage = `Could not get this installation's address from Finest: ${res?.message || "unknown error"}.`;
        this._error = "";
        return;
      }
      this._accessProvisionedAt = res?.fetched?.provisioned_at || "";
      this._accessWanIpTouched = false;
      const applied = res?.apply || {};
      this._accessSnapshot = applied.nestfi || this._accessSnapshot;
      if (this._accessSnapshot && res?.fetched?.wan_ip) {
        this._accessSnapshot = {
          ...this._accessSnapshot,
          wan_ip: res.fetched.wan_ip,
        };
      }
      this._accessAddons = applied.addons || this._accessAddons;
      if (applied.form_defaults) this._accessFormDefaults = applied.form_defaults;
      this._accessCanStart = Boolean(
        this._accessSnapshot?.access_core && this._accessFormDefaults?.ready
      );
      this._webrtcAccessReady = this._accessCanStart;
      this._webrtcSettingsTouched = false;
      await this._loadWebRtcSettings(true);
      this._renderNestfiAddonStatus();
      this._renderAccessStatusView();
      this._syncWebRtcSettingsChrome();
      this._renderWebRtcCoturnStatus();
      this._renderWebRtcLanDnsStatus();
      const wanNote =
        res?.fetched?.wan_ip_source === "override"
          ? ` Remote access points to ${res.fetched.wan_ip} (the address entered above).`
          : res?.fetched?.wan_ip
            ? ` Remote access points to ${res.fetched.wan_ip}.`
            : "";
      this._accessFailed = !res?.ok;
      this._accessMessage = res?.ok
        ? `Address received from Finest and applied.${wanNote}`
        : "Finest sent the address, but not everything could be applied. Open Details below to see which add-on is not ready.";
      this._error = "";
    } catch (e) {
      this._error = String(e?.message || e);
    } finally {
      this._accessRefetching = false;
      this._syncNestfiAccessChrome();
    }
    // Re-run outside the guard above, which is still armed inside `try`.
    if (this._accessPendingCoreChange) {
      this._accessPendingCoreChange = false;
      await this._refetchNestfiAccess(true);
    }
  }

  async _startNestfiAddon(which) {
    if (!this._hass || this._accessStarting) return;
    if (which === "traefik" && !this._accessCanStartTraefik()) {
      this._accessFailed = true;
      this._accessMessage =
        "Get the remote access settings from Finest first.";
      this._syncNestfiAccessChrome();
      return;
    }
    this._accessStarting = which;
    this._accessMessage = "";
    this._accessFailed = false;
    this._syncNestfiAccessChrome();
    try {
      const res = await this._call("finest_app/start_nestfi_addon", { addon: which });
      this._accessFailed = Boolean(res?.state) && res.state !== "started";
      this._accessMessage = `${which === "traefik" ? "Remote access add-on" : which}: ${
        res?.state === "started" || !res?.state ? "running" : res.state
      }${res?.boot === "auto" ? ", starts on its own" : ""}.`;
      await this._loadNestfiAccess(true);
      this._error = "";
    } catch (e) {
      this._error = String(e?.message || e);
    } finally {
      this._accessStarting = null;
      this._syncNestfiAccessChrome();
    }
  }

  async _loadWebRtcSettings(force = false) {
    if (!this._hass || this._webrtcSettingsLoading) return;
    if (!force && this._webrtcSettings) return;
    this._webrtcSettingsLoading = true;
    this._syncWebRtcSettingsChrome();
    try {
      const res = await this._call("finest_app/get_webrtc_turn_settings");
      this._webrtcSettings = res?.settings || null;
      this._webrtcCoturn = res?.coturn || null;
      this._webrtcLanDns =
        res?.lan_dns && typeof res.lan_dns === "object" ? res.lan_dns : null;
      this._webrtcAccessReady =
        typeof res?.can_configure_webrtc === "boolean"
          ? Boolean(res.can_configure_webrtc)
          : typeof res?.access_ready === "boolean"
            ? Boolean(res.access_ready)
            : null;
      this._webrtcDerivedFromAccess =
        res?.derived_from_access && typeof res.derived_from_access === "object"
          ? res.derived_from_access
          : null;
      this._error = "";
      if (!this._webrtcSettingsTouched) this._syncWebRtcSettingsForm();
      this._renderWebRtcCoturnStatus();
      this._renderWebRtcLanDnsStatus();
      if (!this._webrtcLastSave) {
        this._renderWebRtcPortForwards(res?.port_forwards_preview || []);
      }
    } catch (e) {
      this._error = String(e?.message || e);
    } finally {
      this._webrtcSettingsLoading = false;
      this._syncWebRtcSettingsChrome();
      if (this._onConnectionTabs()) this._renderActiveMainTab();
    }
  }

  _webrtcCanConfigure() {
    if (typeof this._webrtcAccessReady === "boolean") return this._webrtcAccessReady;
    return this._accessCanStartTraefik();
  }

  _syncWebRtcSettingsForm() {
    const root = this._root();
    if (!root || this._webrtcSettingsTouched) return;
    const s = this._webrtcSettings;
    if (!s) return;
    const setVal = (id, value) => {
      const el = root.getElementById(id);
      if (el) el.value = value == null ? "" : String(value);
    };
    setVal("webrtc-listening-ip", s.listening_ip || "");
    const derived = this._webrtcDerivedFromAccess || {};
    setVal(
      "webrtc-external-ip",
      derived.external_ip || s.external_ip || "",
    );
    setVal("webrtc-turn-username", s.turn_username || "");
    setVal("webrtc-turn-password", s.turn_password || "");
    setVal(
      "webrtc-turn-realm",
      derived.turn_realm || s.turn_realm || "",
    );
    setVal("webrtc-min-port", s.min_port ?? 48000);
    setVal("webrtc-max-port", s.max_port ?? 49000);
    setVal("webrtc-listen", s.webrtc_listen || ":18555");
  }

  _syncWebRtcSettingsChrome() {
    const root = this._root();
    if (!root) return;
    const loading = root.getElementById("webrtc-settings-loading");
    const saving = root.getElementById("webrtc-settings-saving");
    const saveBtn = root.getElementById("save-webrtc-settings");
    const restartBtn = root.getElementById("restart-ha-webrtc");
    const refreshBtn = root.getElementById("refresh-webrtc-settings");
    const busy = this._webrtcSettingsLoading || this._webrtcSettingsSaving;
    const restartRequired = Boolean(this._webrtcRestartRequired);
    const accessReady = this._webrtcCanConfigure();
    const gate = root.getElementById("webrtc-access-gate");
    const configRoot = root.getElementById("webrtc-config-root");
    if (gate) {
      if (accessReady) {
        this._fillStatusCard(gate, { hidden: true });
      } else {
        this._fillStatusCard(gate, {
          title: "Camera streaming",
          badges: [["Not ready", "warn"]],
          note: "Set up remote access first; the relay takes its name from it.",
          tone: "warn",
        });
      }
    }
    if (configRoot) configRoot.classList.toggle("disabled-fieldset", !accessReady);
    if (loading) loading.hidden = !this._webrtcSettingsLoading;
    if (saving) saving.hidden = !this._webrtcSettingsSaving;
    // The relay runs while Self-hosted relay is the saved choice. Until then
    // the Save under the choices turns it on (finest_app/save_camera_relay)
    // and these fields only show what it will use.
    const enabled = Boolean(this._webrtcSettings?.enabled);
    const offHint = root.getElementById("webrtc-off-hint");
    if (offHint) offHint.hidden = enabled || !this._webrtcSettings;
    if (saveBtn) {
      saveBtn.hidden = restartRequired || !enabled;
      saveBtn.disabled = busy || restartRequired || !accessReady;
      saveBtn.title = accessReady
        ? ""
        : "Set up remote access first.";
    }
    if (restartBtn) {
      restartBtn.hidden = !restartRequired;
      restartBtn.disabled = !restartRequired || busy;
    }
    if (refreshBtn) refreshBtn.disabled = busy;

    const fields = root.getElementById("webrtc-enabled-fields");
    if (fields) {
      fields.classList.toggle("disabled-fieldset", !enabled || !accessReady);
      for (const input of fields.querySelectorAll("input")) {
        input.disabled = !enabled || !accessReady;
      }
    }
  }

  // i-<core> has a public A record at the home's WAN address by design, so the
  // LAN fast path exists only where the home's own DNS overrides it. Nothing
  // provisions that override and nothing else reports it: a home without it
  // works over NAT hairpin and says nothing until something depends on local
  // and remote being distinguishable.
  _renderWebRtcLanDnsStatus() {
    const root = this._root();
    if (!root) return;
    const line = root.getElementById("webrtc-lan-dns-status");
    if (!line) return;
    const title = "Home network address";
    if (!this._webrtcCanConfigure()) {
      this._fillStatusCard(line, {
        title,
        badges: [["Not ready", "warn"]],
        note: "Set up remote access above first.",
        tone: "warn",
      });
      return;
    }
    const d = this._webrtcLanDns;
    if (!d) {
      this._fillStatusCard(line, {
        title,
        badges: [["Unknown", "warn"]],
        note: "Reload this page after updating Finest.",
        tone: "warn",
      });
      return;
    }
    const byStatus = {
      ok: [["In place", "on"], "ok"],
      hairpin: [["Missing", "off"], "warn"],
      stale_override: [["Out of date", "warn"], "warn"],
      foreign: [["Wrong address", "warn"], "warn"],
      unresolved: [["No answer", "warn"], "warn"],
      unknown: [["Unknown", "warn"], "warn"],
    };
    const [badge, tone] = byStatus[String(d.status || "unknown")] ||
      byStatus.unknown;
    this._fillStatusCard(line, {
      title,
      badges: [badge],
      meta: d.hostname || "",
      note: d.summary || "",
      tone,
    });
  }

  _renderWebRtcCoturnStatus() {
    const root = this._root();
    if (!root) return;
    const line = root.getElementById("webrtc-coturn-status");
    if (!line) return;
    if (!this._webrtcCanConfigure()) {
      this._fillStatusCard(line, {
        title: "Coturn add-on",
        badges: [["Not ready", "warn"]],
        note: "Set up remote access above first.",
        tone: "warn",
      });
      return;
    }
    const c = this._webrtcCoturn;
    const enabled = Boolean(this._webrtcSettings?.enabled);
    if (!c) {
      this._fillStatusCard(line, {
        title: "Coturn add-on",
        badges: [["Unknown", "warn"]],
        tone: "warn",
      });
      return;
    }
    if (!c.supervised) {
      this._fillStatusCard(line, {
        title: "Coturn add-on",
        badges: [["Add-ons not available", "warn"]],
        note: "Save still updates the camera settings. Install Coturn yourself, or use Home Assistant OS.",
        tone: "warn",
      });
      return;
    }
    if (!c.installed) {
      this._fillStatusCard(line, {
        title: "Coturn add-on",
        badges: [["Not installed", "off"]],
        note: enabled
          ? "Save installs Coturn from the Finest add-on store."
          : "The relay is turned off.",
        tone: "warn",
      });
      return;
    }
    const state = String(c.state || (c.running ? "started" : "stopped")).toLowerCase();
    const running = state === "started" || state === "running" || Boolean(c.running);
    if (!enabled && !running) {
      this._fillStatusCard(line, {
        title: "Coturn add-on",
        badges: [["Installed", "on"], ["Turned off", "off"]],
        meta: c.slug || "",
        note: 'Turn on "Relay camera video when needed" to start it.',
        tone: "warn",
      });
      return;
    }
    this._fillStatusCard(line, {
      title: "Coturn add-on",
      badges: [
        ["Installed", "on"],
        [running ? "Running" : state === "stopped" ? "Stopped" : state, running ? "on" : "off"],
      ],
      meta: c.slug || "coturn",
      tone: running ? "ok" : "warn",
    });
  }

  _renderWebRtcPortForwards(items) {
    const root = this._root();
    if (!root) return;
    const wrap = root.getElementById("webrtc-port-forwards");
    const list = root.getElementById("webrtc-port-forwards-list");
    if (!wrap || !list) return;
    const rows = Array.isArray(items) ? items.filter(Boolean) : [];
    list.innerHTML = "";
    if (!rows.length) {
      wrap.hidden = true;
      return;
    }
    for (const row of rows) {
      const li = document.createElement("li");
      li.textContent = String(row);
      list.appendChild(li);
    }
    wrap.hidden = false;
  }

  async _saveWebRtcSettings(packagesLine = null) {
    if (!this._hass || this._webrtcSettingsSaving) return;
    const root = this._root();
    if (!root) return;
    if (!this._webrtcCanConfigure()) {
      const msgEl = root.getElementById("webrtc-save-message");
      if (msgEl) {
        this._fillStatusCard(msgEl, {
          title: "Camera streaming",
          badges: [["Not ready", "off"]],
          note: "Set up remote access first.",
          tone: "fail",
        });
      }
      this._syncWebRtcSettingsChrome();
      return;
    }
    const msgEl = root.getElementById("webrtc-save-message");
    if (msgEl) this._fillStatusCard(msgEl, { hidden: true });
    this._webrtcSettingsSaving = true;
    this._syncWebRtcSettingsChrome();
    try {
      const payload = {
        // Only reachable while the relay runs (the button is hidden otherwise).
        enabled: Boolean(this._webrtcSettings?.enabled),
        listening_ip: String(
          root.getElementById("webrtc-listening-ip")?.value || ""
        ).trim(),
        external_ip: String(
          root.getElementById("webrtc-external-ip")?.value || ""
        ).trim(),
        turn_username: String(
          root.getElementById("webrtc-turn-username")?.value || ""
        ).trim(),
        turn_password: String(
          root.getElementById("webrtc-turn-password")?.value || ""
        ).trim(),
        turn_realm: String(
          root.getElementById("webrtc-turn-realm")?.value || ""
        ).trim(),
        min_port: Number.parseInt(
          String(root.getElementById("webrtc-min-port")?.value || "48000"),
          10
        ),
        max_port: Number.parseInt(
          String(root.getElementById("webrtc-max-port")?.value || "49000"),
          10
        ),
        webrtc_listen: String(
          root.getElementById("webrtc-listen")?.value || ":18555"
        ).trim(),
      };
      if (packagesLine === "add") payload.packages_line = "add";
      const res = await this._call("finest_app/save_webrtc_turn_settings", payload);
      if (res?.needs_packages_line) {
        // Nothing was saved: configuration.yaml needs a line first, and
        // Finest asks before touching it.
        this._askPackagesLine(res.packages_include, (line) => this._saveWebRtcSettings(line));
        return;
      }
      this._webrtcLastSave = res || null;
      this._webrtcSettings = res?.settings || payload;
      this._webrtcSettingsTouched = false;
      this._syncWebRtcSettingsForm();
      this._renderWebRtcPortForwards(res?.port_forwards || []);
      await this._loadWebRtcSettings(true);
      const errs = Array.isArray(res?.errors) ? res.errors : [];
      const coturn = res?.coturn || {};
      const parts = [];
      if (res?.ok) parts.push("Saved.");
      else parts.push("Saved with warnings.");
      if (res?.ha_webrtc_package_path) {
        parts.push("Camera settings for the app updated.");
      }
      if (coturn?.ok) {
        parts.push(
          coturn.installed_now
            ? "Coturn installed and configured."
            : "Coturn settings applied."
        );
      } else if (coturn?.error === "not_supervised") {
        parts.push("Coturn was not installed because this Home Assistant cannot install add-ons.");
      } else if (coturn?.error) {
        parts.push(`Coturn: ${coturn.error}`);
      }
      if (res?.core_restart_recommended) {
        this._webrtcRestartRequired = true;
        parts.push("Restart Home Assistant to use the new camera settings.");
      }
      if (errs.length) parts.push(errs.join(" · "));
      if (msgEl) {
        this._fillStatusCard(msgEl, {
          title: "Camera streaming",
          badges: [[res?.ok ? "Saved" : "Warnings", res?.ok ? "on" : "warn"]],
          note: parts.join(" "),
          tone: res?.ok ? "ok" : "warn",
        });
      }
      this._error = "";
      this._syncWebRtcSettingsChrome();
    } catch (e) {
      this._error = String(e?.message || e);
      if (msgEl) {
        this._fillStatusCard(msgEl, {
          title: "Camera streaming",
          badges: [["Failed", "off"]],
          note: this._error,
          tone: "fail",
        });
      }
    } finally {
      this._webrtcSettingsSaving = false;
      this._syncWebRtcSettingsChrome();
      this._syncError();
    }
  }

  async _testStatsConnection() {
    if (!this._hass || this._statsSettingsTesting) return;
    const root = this._root();
    if (!root) return;
    const url = root.getElementById("stats-backend-url");
    const token = root.getElementById("stats-home-token");
    this._statsSettingsTesting = true;
    this._statsTestResult = null;
    this._syncStatsSettingsChrome();
    try {
      const defaultStatsUrl = "https://analytics.finest.rs";
      const payload = {
        username: this._username(),
        stats_backend_url: url
          ? String(url.value || defaultStatsUrl).trim()
          : defaultStatsUrl,
      };
      const tokenValue = token ? String(token.value || "").trim() : "";
      if (tokenValue) payload.stats_home_token = tokenValue;
      const res = await this._call("finest_app/test_stats_connection", payload);
      this._statsTestResult = res || {
        ok: false,
        message: "The connection test got no answer.",
      };
      this._error = "";
    } catch (e) {
      this._statsTestResult = {
        ok: false,
        message: String(e?.message || e),
      };
    } finally {
      this._statsSettingsTesting = false;
      this._syncStatsSettingsChrome();
      this._syncError();
    }
  }

  async _loadIntegrationUpdates(force = false) {
    if (!this._hass || this._integrationUpdatesLoading) return;
    // HACS updates a home the owner set up; Finest updates are for installations.
    if (this._statsSettings && this._isOwnHome()) return;
    if (!force && this._integrationReleases) return;
    if (!force && Date.now() < (this._integrationUpdatesRetryAt || 0)) return;
    this._integrationUpdatesLoading = true;
    this._syncIntegrationUpdatesChrome();
    try {
      const [releasesRes, rollbackRes] = await Promise.all([
        this._call("finest_app/list_integration_releases", {
          username: this._username(),
        }),
        this._call("finest_app/get_integration_rollback_status", {
          username: this._username(),
        }),
      ]);
      this._integrationReleases = releasesRes || null;
      this._integrationRollback = rollbackRes || null;
      this._integrationUpdatesRetryAt = 0;
      if (releasesRes) {
        this._integrationRestartRequired = Boolean(
          releasesRes.restart_required
        );
      }
      this._syncIntegrationUpdatesForm();
    } catch (e) {
      this._integrationUpdatesStatus = String(e?.message || e);
      this._integrationUpdatesFailed = true;
      this._integrationUpdatesRetryAt = Date.now() + LOAD_RETRY_PAUSE_MS;
    } finally {
      this._integrationUpdatesLoading = false;
      this._syncIntegrationUpdatesChrome();
      if (this._onConnectionTabs()) this._renderActiveMainTab();
    }
  }

  _syncIntegrationUpdatesForm() {
    const root = this._root();
    if (!root) return;
    const settings = this._statsSettings;
    const configured = Boolean(settings?.stats_configured);
    const select = root.getElementById("integration-release-select");
    const installBtn = root.getElementById("install-integration-release");
    const restartBtn = root.getElementById("restart-home-assistant");
    const restoreBtn = root.getElementById("restore-integration-rollback");
    const rollbackLine = root.getElementById("integration-rollback-line");
    const status = root.getElementById("integration-updates-status");
    const restartRequired = Boolean(this._integrationRestartRequired);
    const releases = Array.isArray(this._integrationReleases?.releases)
      ? this._integrationReleases.releases
      : [];
    const currentVersion = String(
      this._integrationReleases?.current_version || "",
    ).trim();
    const buildStatus = String(
      this._integrationReleases?.current_build_status || "",
    ).trim();
    const rollback = this._integrationRollback || {};
    const previousVersion = String(rollback.version || "").trim();
    if (select) {
      const previous = select.value;
      select.innerHTML = "";
      if (!configured) {
        select.disabled = true;
        const opt = document.createElement("option");
        opt.value = "";
        opt.textContent = "Set up the Finest connection first";
        select.appendChild(opt);
      } else if (!releases.length) {
        select.disabled = true;
        const opt = document.createElement("option");
        opt.value = "";
        opt.textContent = "No versions available";
        select.appendChild(opt);
      } else {
        select.disabled = false;
        for (const row of releases) {
          const version = String(row?.version || "").trim();
          if (!version) continue;
          const opt = document.createElement("option");
          opt.value = version;
          if (version === currentVersion) {
            if (restartRequired) {
              opt.textContent = `${version} (installed, restart needed)`;
            } else if (buildStatus === "modified") {
              opt.textContent = `${version} (modified)`;
            } else {
              opt.textContent = `${version} (current)`;
            }
          } else if (
            restartRequired &&
            previousVersion &&
            version === previousVersion &&
            Boolean(rollback.available)
          ) {
            const previousBuild = String(rollback.build_status || "").trim();
            opt.textContent =
              previousBuild === "modified"
                ? `${version} (previous, modified)`
                : previousBuild === "unreleased"
                  ? `${version} (previous, unpublished)`
                  : `${version} (previous)`;
          } else {
            opt.textContent = version;
          }
          select.appendChild(opt);
        }
        if (
          previous &&
          [...select.options].some((opt) => opt.value === previous)
        ) {
          select.value = previous;
        } else if (
          currentVersion &&
          [...select.options].some((opt) => opt.value === currentVersion)
        ) {
          select.value = currentVersion;
        }
      }
    }
    const rollbackAvailable = Boolean(rollback.available);
    if (restoreBtn) {
      restoreBtn.hidden = !rollbackAvailable;
      restoreBtn.disabled =
        !rollbackAvailable || !configured || this._integrationUpdatesBusy;
    }
    if (rollbackLine) {
      if (rollbackAvailable) {
        const when = rollback.backed_up_at
          ? new Date(rollback.backed_up_at).toLocaleString()
          : "unknown time";
        const rollbackBuild = String(rollback.build_status || "").trim();
        const versionLabel = rollback.version || "unknown";
        const meta =
          rollbackBuild === "modified"
            ? `${versionLabel} (modified)`
            : rollbackBuild === "unreleased"
              ? `${versionLabel} (unpublished)`
              : versionLabel;
        const badges = [["Available", "status-active"]];
        if (rollbackBuild === "modified") {
          badges.push(["Modified", "warn"]);
        } else if (rollbackBuild === "unreleased") {
          badges.push(["Unpublished", "warn"]);
        }
        this._fillStatusCard(rollbackLine, {
          title: "Previous version",
          badges,
          meta,
          note: `Kept since ${when}`,
          tone: "ok",
        });
      } else {
        this._fillStatusCard(rollbackLine, { hidden: true });
      }
    }
    if (installBtn) {
      installBtn.hidden = restartRequired;
      installBtn.disabled =
        restartRequired ||
        !configured ||
        !releases.length ||
        this._integrationUpdatesBusy;
    }
    if (restartBtn) {
      restartBtn.hidden = !restartRequired;
      restartBtn.disabled = !restartRequired || this._integrationUpdatesBusy;
    }
    if (select && restartRequired) {
      select.disabled = true;
    }
    if (status) {
      const text = String(this._integrationUpdatesStatus || "").trim();
      if (!text) {
        this._fillStatusCard(status, { hidden: true });
      } else {
        // Set where the status is written: the wording does not say whether it
        // failed ("Could not download Finest 1.7.1" showed as OK).
        const isFail = Boolean(this._integrationUpdatesFailed);
        const isBusy = !isFail && this._integrationUpdatesBusy;
        this._fillStatusCard(status, {
          title: "Update",
          badges: [
            [
              isFail ? "Failed" : isBusy ? "Working…" : "OK",
              isFail ? "off" : isBusy ? "warn" : "on",
            ],
          ],
          note: text,
          tone: isFail ? "fail" : isBusy ? "warn" : "ok",
        });
      }
    }
  }

  async _restartHomeAssistant(reason = "integration") {
    if (!this._hass) return;
    if (reason === "integration" && this._integrationUpdatesBusy) return;
    if (reason === "webrtc" && this._webrtcSettingsSaving) return;
    const message =
      reason === "webrtc"
        ? "Restart Home Assistant now to use the new camera settings?"
        : reason === "notice"
          ? "Restart Home Assistant now to finish what Finest changed?"
          : "Restart Home Assistant now to start using the new version of Finest?";
    if (!window.confirm(message)) {
      return;
    }
    if (reason === "integration") {
      this._integrationUpdatesBusy = true;
      this._integrationUpdatesStatus = "Restarting Home Assistant…";
      this._integrationUpdatesFailed = false;
      this._syncIntegrationUpdatesChrome();
    } else if (reason === "webrtc") {
      this._webrtcSettingsSaving = true;
      this._syncWebRtcSettingsChrome();
    }
    // Before the call: the connection can drop before the call returns. The
    // frontend answers the call itself when the connection drops under a
    // restart (serviceCallWillDisconnect), so getting here is no sign that
    // Home Assistant is back; the watch decides when it is.
    this._startRestartWatch({ ours: true });
    try {
      await this._hass.callService("homeassistant", "restart");
    } catch (e) {
      this._stopRestartWatch();
      const err = String(e?.message || e);
      if (reason === "integration") {
        this._integrationUpdatesStatus = err;
        this._integrationUpdatesFailed = true;
        this._integrationUpdatesBusy = false;
        this._syncIntegrationUpdatesChrome();
      } else if (reason === "notice") {
        this._error = err;
        this._syncError();
      } else {
        this._error = err;
        this._webrtcSettingsSaving = false;
        this._syncWebRtcSettingsChrome();
        this._syncError();
      }
    }
  }

  // ---- Home Assistant restarts ------------------------------------------
  // The connection fires "disconnected" when the socket drops and "ready"
  // when it is back. Nothing here listened, so a restart left the page on
  // stale data, and a restart asked for here stayed "Restarting Home
  // Assistant… Working…" with its buttons off until the tab was closed.
  // Now a card says what is happening and restartWatchStep decides when the
  // page reloads (new panel code) or loads its data again.

  _onHaDisconnected = () => {
    this._startRestartWatch({ ours: false });
    if (this._restartWatch) this._restartWatch.sawDrop = true;
    this._syncRestartBanner();
  };

  _onHaReady = () => {
    if (this._restartWatch) this._scheduleRestartWatch(0);
  };

  _bindConnectionWatch() {
    const conn = this._hass?.connection;
    if (!conn || typeof conn.addEventListener !== "function") return;
    if (this._watchedConnection === conn) return;
    this._unbindConnectionWatch();
    this._watchedConnection = conn;
    conn.addEventListener("disconnected", this._onHaDisconnected);
    conn.addEventListener("ready", this._onHaReady);
    // Dropped while this element was detached: the event was missed.
    if (conn.connected === false) this._onHaDisconnected();
  }

  _unbindConnectionWatch() {
    const conn = this._watchedConnection;
    if (conn && typeof conn.removeEventListener === "function") {
      conn.removeEventListener("disconnected", this._onHaDisconnected);
      conn.removeEventListener("ready", this._onHaReady);
    }
    this._watchedConnection = null;
  }

  _startRestartWatch({ ours = false } = {}) {
    if (this._restartWatch) {
      if (ours) this._restartWatch.ours = true;
    } else {
      this._restartWatch = {
        ours: Boolean(ours),
        sawDrop: false,
        startedAt: Date.now(),
        timer: null,
        busy: false,
        phase: "down",
        gaveUp: false,
        errorBefore: this._error || "",
      };
    }
    this._scheduleRestartWatch(RESTART_WATCH_POLL_MS);
    this._syncRestartBanner();
  }

  _stopRestartWatch() {
    const w = this._restartWatch;
    if (w?.timer != null) clearTimeout(w.timer);
    this._restartWatch = null;
    this._syncRestartBanner();
  }

  _scheduleRestartWatch(ms) {
    const w = this._restartWatch;
    if (!w || w.gaveUp || !this.isConnected) return;
    if (w.timer != null) clearTimeout(w.timer);
    w.timer = setTimeout(() => {
      w.timer = null;
      void this._tickRestartWatch();
    }, ms);
  }

  /** The `?v=` of the Finest panel Home Assistant has registered now. */
  _servedPanelVersion() {
    const panels = this._hass?.panels;
    if (!panels || typeof panels !== "object") return "";
    for (const p of Object.values(panels)) {
      const cfg = p?.config?._panel_custom;
      if (cfg?.name !== "finest-panel") continue;
      try {
        return new URL(String(cfg.js_url || ""), location.href).searchParams.get("v") || "";
      } catch {
        return "";
      }
    }
    return "";
  }

  /** Whether Finest's own commands answer, within RESTART_PROBE_TIMEOUT_MS.
   * Home Assistant takes the connection back before Finest has set up. */
  async _finestAnswers() {
    let timer = null;
    try {
      await Promise.race([
        this._hass.callWS({ type: "finest_app/get_capabilities" }),
        new Promise((_, reject) => {
          timer = setTimeout(() => reject(new Error("timeout")), RESTART_PROBE_TIMEOUT_MS);
        }),
      ]);
      return true;
    } catch {
      return false;
    } finally {
      if (timer != null) clearTimeout(timer);
    }
  }

  async _tickRestartWatch() {
    const w = this._restartWatch;
    if (!w || w.busy || !this.isConnected || !this._hass) return;
    w.busy = true;
    let step = "wait";
    try {
      const conn = this._hass.connection;
      const seen = {
        now: Date.now(),
        connected: Boolean(conn) && conn.connected !== false,
        haState: this._hass.config?.state || "",
        finestAnswers: null,
        servedVersion: this._servedPanelVersion(),
        loadedVersion: globalThis.__finestPanelJsVersion || "",
      };
      step = restartWatchStep(w, seen);
      if (step === "probe") {
        seen.finestAnswers = await this._finestAnswers();
        if (this._restartWatch !== w) return;
        seen.connected = Boolean(this._hass?.connection) && this._hass.connection.connected !== false;
        seen.servedVersion = this._servedPanelVersion();
        step = restartWatchStep(w, seen);
      }
      w.phase =
        !seen.connected || (w.ours && !w.sawDrop) ? "down" : "starting";
    } finally {
      w.busy = false;
    }
    if (this._restartWatch !== w) return;
    if (step === "reload" && this._reloadAfterRestart(w.ours)) return;
    if (step === "reload" || step === "refresh") {
      this._recoverAfterRestart(w);
      return;
    }
    if (Date.now() - w.startedAt > RESTART_GIVE_UP_MS) {
      w.gaveUp = true;
    } else {
      this._scheduleRestartWatch(RESTART_WATCH_POLL_MS);
    }
    this._syncRestartBanner();
  }

  _reloadAfterRestart(ours) {
    // The stamp the version check at the top of this file uses, so the two
    // never reload one after the other. A restart this page asked for always
    // reloads: the stamp only stops loops, and that cannot loop.
    const key = "finestPanelReloadedAt";
    try {
      if (!ours && Date.now() - Number(sessionStorage.getItem(key) || 0) <= 30000) {
        return false;
      }
      sessionStorage.setItem(key, String(Date.now()));
    } catch {
      if (!ours) return false;
    }
    this._restartReloading = true;
    this._syncRestartBanner();
    location.reload();
    return true;
  }

  /** Same panel code, Home Assistant back: drop what the outage left
   * behind and load the open tab's data again. */
  _recoverAfterRestart(w) {
    this._stopRestartWatch();
    if (this._error && this._error !== w.errorBefore) {
      this._error = "";
      this._syncError();
    }
    if (this._integrationUpdatesStatus === "Restarting Home Assistant…") {
      this._integrationUpdatesStatus = "";
      this._integrationUpdatesBusy = false;
      this._syncIntegrationUpdatesChrome();
    }
    // Home Assistant answers again: what failed during the outage may load now.
    this._statsSettingsRetryAt = 0;
    this._integrationUpdatesRetryAt = 0;
    if (!this._hasShellDom()) return;
    void this._loadHomeHead();
    if (this._integrationReleases) void this._loadIntegrationUpdates(true);
    this._primeMainTabData(this._mainTab);
  }

  _syncRestartBanner() {
    const w = this._restartWatch;
    const show =
      Boolean(this._restartReloading) ||
      (Boolean(w) && (w.ours || Date.now() - w.startedAt >= RESTART_BANNER_DELAY_MS));
    this.toggleAttribute("data-restarting", show);
    const root = this._root();
    const card = root?.getElementById("restart-banner");
    if (!card) return;
    card.hidden = !show;
    if (!show) return;
    const title = root.getElementById("restart-banner-title");
    const note = root.getElementById("restart-banner-note");
    const slow = Boolean(w) && (w.gaveUp || Date.now() - w.startedAt > RESTART_SLOW_MS);
    let titleText;
    if (this._restartReloading) titleText = "Finest is back. Reloading…";
    else if (w.phase === "starting") titleText = "Home Assistant is starting…";
    else if (w.ours) titleText = "Restarting Home Assistant…";
    else titleText = "Reconnecting to Home Assistant…";
    let noteText;
    if (this._restartReloading) noteText = "";
    else if (slow) {
      noteText =
        "This is taking longer than usual. Reload the page if it doesn't come back by itself.";
    } else if (w.ours) {
      noteText = "This page reloads by itself once Finest is back. It usually takes a minute or two.";
    } else {
      noteText =
        "Home Assistant may be restarting, for example after a Finest update. This page comes back by itself.";
    }
    if (title) title.textContent = titleText;
    if (note) {
      note.textContent = noteText;
      note.hidden = !noteText;
    }
  }

  _syncIntegrationUpdatesChrome() {
    const root = this._root();
    if (!root) return;
    const loading = root.getElementById("integration-updates-loading");
    const busy = root.getElementById("integration-updates-busy");
    if (loading) loading.hidden = !this._integrationUpdatesLoading;
    if (busy) busy.hidden = !this._integrationUpdatesBusy;
    this._syncIntegrationUpdatesForm();
  }

  async _installIntegrationRelease() {
    if (!this._hass || this._integrationUpdatesBusy) return;
    const root = this._root();
    if (!root) return;
    const select = root.getElementById("integration-release-select");
    const version = select ? String(select.value || "").trim() : "";
    if (!version) return;
    const currentVersion = String(this._integrationReleases?.current_version || "");
    if (
      !window.confirm(
        `Install Finest ${version}?` +
          (currentVersion ? ` It replaces ${currentVersion}.` : "")
      )
    ) {
      return;
    }
    this._integrationUpdatesBusy = true;
    this._integrationUpdatesStatus = "";
    this._integrationUpdatesFailed = false;
    this._syncIntegrationUpdatesChrome();
    try {
      const res = await this._call("finest_app/install_integration_release", {
        username: this._username(),
        version,
      });
      this._integrationRestartRequired = true;
      this._integrationUpdatesStatus = `Installed ${res?.installed_version || version}. Restart Home Assistant to start using it.`;
      this._integrationReleases = null;
      this._integrationRollback = null;
      await this._loadIntegrationUpdates(true);
      this._syncIntegrationUpdatesChrome();
    } catch (e) {
      this._integrationUpdatesStatus = String(e?.message || e);
      this._integrationUpdatesFailed = true;
    } finally {
      this._integrationUpdatesBusy = false;
      this._syncIntegrationUpdatesChrome();
    }
  }

  async _restoreIntegrationRollback() {
    if (!this._hass || this._integrationUpdatesBusy) return;
    const rollback = this._integrationRollback || {};
    const version = String(rollback.version || "previous version");
    const rollbackBuild = String(rollback.build_status || "").trim();
    const versionLabel =
      rollbackBuild === "modified"
        ? `${version} (modified)`
        : rollbackBuild === "unreleased"
          ? `${version} (unpublished)`
          : version;
    if (!window.confirm(`Go back to ${versionLabel}? The installed version will be replaced.`)) {
      return;
    }
    this._integrationUpdatesBusy = true;
    this._integrationUpdatesStatus = "";
    this._integrationUpdatesFailed = false;
    this._syncIntegrationUpdatesChrome();
    try {
      const res = await this._call("finest_app/restore_integration_rollback", {
        username: this._username(),
      });
      this._integrationRestartRequired = true;
      this._integrationUpdatesStatus = `Restored ${res?.restored_version || version}. Restart Home Assistant to start using it.`;
      this._integrationReleases = null;
      this._integrationRollback = null;
      await this._loadIntegrationUpdates(true);
      this._syncIntegrationUpdatesChrome();
    } catch (e) {
      this._integrationUpdatesStatus = String(e?.message || e);
      this._integrationUpdatesFailed = true;
    } finally {
      this._integrationUpdatesBusy = false;
      this._syncIntegrationUpdatesChrome();
    }
  }

  /** Things with no device: the stored list, one entity ID per line, as the
   * integration last answered it (unless an add or remove is on its way). */
  _syncRelatedManualEntitiesForm() {
    if (this._relatedManualEntitiesTouched) return;
    const integration = this._dashboard?.integration;
    if (!integration) return;
    this._relatedManualEntitiesText = String(integration.related_manual_entity_ids_text || "");
  }

  _syncRelatedVisibilityChrome() {
    const root = this._root();
    if (!root) return;
    const loading = root.getElementById("related-loading");
    if (loading) {
      loading.hidden = !(this._relatedVisibilityLoading || this._translationLoading);
    }
    const failed = this._devicesSaveFailed.size > 0;
    const pending =
      this._relatedVisibilitySaving ||
      this._translationSaving ||
      (this._relatedVisibilityDirty && this._relatedSaveTimer != null) ||
      (this._translationCanEdit && this._translationDirty.size > 0 && !failed);
    const status = root.getElementById("related-save-status");
    if (status) {
      const recentlySaved = Date.now() - (this._devicesSavedAt || 0) < 2500;
      const text = failed ? "Not saved" : pending ? "Saving…" : recentlySaved ? "Saved" : "";
      if (status.textContent !== text) status.textContent = text;
      status.classList.toggle("warn", failed);
    }
    const retry = root.getElementById("related-save-retry");
    if (retry) retry.hidden = !failed || pending;
    const hint = root.getElementById("translation-permission-hint");
    if (hint) hint.hidden = !this._translationCatalog || this._translationCanEdit;
    for (const btn of root.querySelectorAll("#related-filter-chips button[data-related-filter]")) {
      const on = btn.getAttribute("data-related-filter") === this._devicesFilter;
      btn.classList.toggle("active", on);
      btn.setAttribute("aria-pressed", on ? "true" : "false");
    }
  }

  /** One save finished (`kind` "visibility" or "names"): say Saved, or keep
   * Not saved with Try again until it goes through. */
  _noteDevicesSaved(kind, ok) {
    if (ok) {
      this._devicesSaveFailed.delete(kind);
      this._devicesSavedAt = Date.now();
      if (!this._devicesSaveFailed.size) this._error = "";
      if (this._devicesSavedTimer != null) clearTimeout(this._devicesSavedTimer);
      this._devicesSavedTimer = setTimeout(() => {
        this._devicesSavedTimer = null;
        this._syncRelatedVisibilityChrome();
      }, 2600);
    } else {
      this._devicesSaveFailed.add(kind);
    }
    this._syncError();
    this._syncRelatedVisibilityChrome();
  }

  _friendlyNameForEntity(entityId) {
    const st = this._hass?.states?.[entityId];
    return (
      st?.attributes?.friendly_name ||
      entityId?.split(".")?.[1]?.replace(/_/g, " ") ||
      entityId ||
      ""
    );
  }

  _dashboardPreviewLocaleTag() {
    const raw = String(this._hass?.locale?.language || "en").trim().toLowerCase();
    return raw.startsWith("sr") ? "sr" : "en";
  }

  _dashboardCardDisplayName(entityId, sortMode) {
    const id = String(entityId || "").trim().toLowerCase();
    if (!id) return "";
    const ent = this._findTranslationEntity(id);
    if (ent) {
      const sort = String(sortMode || "").trim().toLowerCase() === "device" ? "device" : "room";
      const locale = this._dashboardPreviewLocaleTag();
      const preview = this._translationTilePreview(ent, locale, sort);
      if (preview) return String(preview);
    }
    return this._friendlyNameForEntity(id) || id;
  }

  _isHelperEntityId(entityId) {
    const id = String(entityId || "").trim().toLowerCase();
    if (!id || !id.includes(".")) return false;
    const domain = id.split(".", 1)[0];
    return (
      domain === "input_boolean" ||
      domain === "input_number" ||
      domain === "input_select" ||
      domain === "input_text" ||
      domain === "counter" ||
      domain === "timer" ||
      domain === "group" ||
      domain === "sun"
    );
  }

  _helperVisibilityCandidates() {
    const set = new Set();
    for (const entityId of Object.keys(this._hass?.states || {})) {
      const id = String(entityId || "").trim().toLowerCase();
      if (this._isHelperEntityId(id)) set.add(id);
    }
    for (const entityId of this._dashboard?.integration?.helpers_visible_allowlist || []) {
      const id = String(entityId || "").trim().toLowerCase();
      if (this._isHelperEntityId(id)) set.add(id);
    }
    return [...set].sort((a, b) => {
      const fa = this._friendlyNameForEntity(a);
      const fb = this._friendlyNameForEntity(b);
      const byName = String(fa || "").localeCompare(String(fb || ""));
      if (byName !== 0) return byName;
      return a.localeCompare(b);
    });
  }

  _normalizeHaIcon(icon) {
    const value = String(icon || "").trim();
    if (!value) return null;
    return value.includes(":") ? value : `mdi:${value}`;
  }

  _templateSourceEntityRow(entityId) {
    const id = String(entityId || "").trim().toLowerCase();
    if (!id) return null;
    return (
      this._templateDeviceEntityRows().find(
        (row) => String(row?.entity_id || "").trim().toLowerCase() === id
      ) || null
    );
  }

  _entityRegistryEntry(entityId) {
    const id = String(entityId || "").trim().toLowerCase();
    if (!id) return null;
    const fromHass = this._hass?.entities?.[id];
    if (fromHass) return fromHass;
    if (this._entityRegistryCache instanceof Map) {
      return this._entityRegistryCache.get(id) || null;
    }
    return null;
  }

  async _ensureEntityRegistryCache() {
    if (this._entityRegistryCache instanceof Map && this._entityRegistryCache.size > 0) {
      return;
    }
    if (this._hass?.entities && typeof this._hass.entities === "object") {
      const map = new Map();
      for (const [entityId, row] of Object.entries(this._hass.entities)) {
        const id = String(entityId || "").trim().toLowerCase();
        if (id) map.set(id, row);
      }
      if (map.size > 0) {
        this._entityRegistryCache = map;
        return;
      }
    }
    if (this._entityRegistryCacheLoading || !this._hass) return;
    this._entityRegistryCacheLoading = true;
    try {
      const rows = await this._call("config/entity_registry/list");
      const map = new Map();
      for (const row of Array.isArray(rows) ? rows : []) {
        const id = String(row?.entity_id || "").trim().toLowerCase();
        if (id) map.set(id, row);
      }
      this._entityRegistryCache = map;
      const root = this._root();
      if (!root) return;
      for (const boxId of ["dashboard-template-root", "related-root"]) {
        const box = root.getElementById(boxId);
        if (box?.isConnected) this._hydrateRelatedIconSlots(box);
      }
      if (this._mainTab === "related") {
        this._scheduleRelatedAvailabilityRefresh();
      }
    } catch {
      if (!(this._entityRegistryCache instanceof Map)) {
        this._entityRegistryCache = new Map();
      }
    } finally {
      this._entityRegistryCacheLoading = false;
    }
  }

  _stateForEntityIcon(entityId) {
    const raw = String(entityId || "").trim();
    const id = raw.toLowerCase();
    if (!id) return null;
    const live = this._hass?.states?.[id] ?? this._hass?.states?.[raw];
    const sourceRow = this._templateSourceEntityRow(id);
    const reg = this._entityRegistryEntry(id);
    const base = live
      ? { ...live, attributes: { ...(live.attributes || {}) } }
      : {
          entity_id: id,
          state: "unavailable",
          attributes: {},
        };
    if (!base.entity_id) base.entity_id = id;
    const icon = base.attributes?.icon || reg?.icon || sourceRow?.icon || "";
    if (icon && !base.attributes.icon) {
      const normalized = this._normalizeHaIcon(icon);
      if (normalized) base.attributes.icon = normalized;
    }
    const deviceClass =
      base.attributes?.device_class || reg?.device_class || sourceRow?.device_class || "";
    if (deviceClass && !base.attributes.device_class) {
      base.attributes.device_class = String(deviceClass);
    }
    return base;
  }

  _mdiIconForDeviceClass(domain, deviceClass, attrs = {}) {
    const d = String(domain || "").trim().toLowerCase();
    const dc = String(deviceClass || "").trim().toLowerCase();
    if (!dc) {
      if (d === "cover") return "mdi:window-shutter";
      if (d === "device_tracker") {
        const sourceType = String(attrs?.source_type || "").trim().toLowerCase();
        const bySource = {
          mobile_app: "mdi:cellphone",
          gps: "mdi:crosshairs-gps",
          router: "mdi:router-wireless",
          router_mikrotik: "mdi:router-wireless",
          bluetooth: "mdi:bluetooth",
          bluetooth_le: "mdi:bluetooth",
          owntracks: "mdi:account",
          mqtt: "mdi:account",
        };
        return bySource[sourceType] || "mdi:account";
      }
      return null;
    }
    if (d === "binary_sensor") {
      const byClass = {
        battery: "mdi:battery",
        battery_charging: "mdi:battery-charging",
        carbon_monoxide: "mdi:smoke-detector",
        cold: "mdi:snowflake",
        connectivity: "mdi:close-network",
        door: "mdi:door",
        garage_door: "mdi:garage",
        gas: "mdi:gas-cylinder",
        heat: "mdi:fire",
        light: "mdi:brightness-5",
        lock: "mdi:lock",
        moisture: "mdi:water",
        motion: "mdi:motion-sensor",
        moving: "mdi:arrow-decision-auto",
        occupancy: "mdi:home-account",
        opening: "mdi:window-open",
        plug: "mdi:power-plug",
        power: "mdi:power-plug",
        presence: "mdi:home-account",
        problem: "mdi:alert",
        running: "mdi:play",
        safety: "mdi:shield-alert",
        smoke: "mdi:smoke-detector",
        sound: "mdi:volume-high",
        tamper: "mdi:lock-alert",
        update: "mdi:package",
        vibration: "mdi:vibrate",
        window: "mdi:window-open",
      };
      return byClass[dc] || null;
    }
    if (d === "sensor") {
      const byClass = {
        apparent_power: "mdi:flash",
        aqi: "mdi:air-filter",
        atmospheric_pressure: "mdi:weather-cloudy",
        battery: "mdi:battery",
        carbon_dioxide: "mdi:molecule-co2",
        carbon_monoxide: "mdi:molecule-co2",
        current: "mdi:current-ac",
        energy: "mdi:lightning-bolt",
        humidity: "mdi:water-percent",
        illuminance: "mdi:brightness-5",
        moisture: "mdi:water-percent",
        nitrogen_dioxide: "mdi:molecule",
        ozone: "mdi:molecule",
        pm10: "mdi:molecule",
        pm25: "mdi:molecule",
        power: "mdi:flash",
        power_factor: "mdi:flash",
        pressure: "mdi:gauge",
        signal_strength: "mdi:wifi",
        temperature: "mdi:thermometer",
        volatile_organic_compounds: "mdi:molecule",
        voltage: "mdi:sine-wave",
        weight: "mdi:weight",
      };
      return byClass[dc] || null;
    }
    if (d === "cover") {
      const byClass = {
        awning: "mdi:store",
        blind: "mdi:blinds",
        curtain: "mdi:curtains",
        damper: "mdi:valve",
        door: "mdi:door",
        garage: "mdi:garage",
        gate: "mdi:gate",
        shade: "mdi:roller-shade",
        shutter: "mdi:window-shutter",
        window: "mdi:window-open",
      };
      return byClass[dc] || "mdi:window-shutter";
    }
    if (d === "switch" && dc === "outlet") return "mdi:power-plug";
    return null;
  }

  _resolveEntityIconString(entityId, state) {
    const id = String(entityId || "").trim().toLowerCase();
    if (!id) return null;
    const attrs = state?.attributes || {};
    const attrIcon = attrs.icon;
    if (typeof attrIcon === "string" && attrIcon.trim()) {
      return this._normalizeHaIcon(attrIcon);
    }
    const reg = this._entityRegistryEntry(id);
    if (reg?.icon) return this._normalizeHaIcon(reg.icon);
    const sourceRow = this._templateSourceEntityRow(id);
    if (sourceRow?.icon) return this._normalizeHaIcon(sourceRow.icon);
    const deviceId = String(reg?.device_id || sourceRow?.device_id || attrs.device_id || "").trim();
    if (deviceId) {
      const deviceIcon = this._hass?.devices?.[deviceId]?.icon;
      if (deviceIcon) return this._normalizeHaIcon(deviceIcon);
    }
    const domain = id.includes(".") ? id.split(".")[0] : "";
    const deviceClass = attrs.device_class || reg?.device_class || sourceRow?.device_class;
    const classIcon = this._mdiIconForDeviceClass(domain, deviceClass, attrs);
    if (classIcon) return classIcon;
    return this._mdiIconForDomain(domain);
  }

  _createEntityIconElement(entityId) {
    const id = String(entityId || "").trim();
    if (!id) return null;
    const state = this._stateForEntityIcon(id);
    if (customElements.get("state-icon") && state) {
      const stateIcon = document.createElement("state-icon");
      stateIcon.hass = this._hass;
      stateIcon.state = state;
      return stateIcon;
    }
    const icon = this._resolveEntityIconString(id, state);
    if (icon && customElements.get("ha-icon")) {
      const haIcon = document.createElement("ha-icon");
      haIcon.icon = icon;
      return haIcon;
    }
    return null;
  }

  _mdiIconForDomain(domain) {
    const d = String(domain || "").trim().toLowerCase();
    const byDomain = {
      sensor: "mdi:chart-line",
      binary_sensor: "mdi:radiobox-marked",
      light: "mdi:lightbulb",
      switch: "mdi:toggle-switch",
      cover: "mdi:window-shutter",
      lock: "mdi:lock",
      climate: "mdi:thermostat",
      fan: "mdi:fan",
      media_player: "mdi:play-circle",
      camera: "mdi:camera",
      person: "mdi:account",
      device_tracker: "mdi:crosshairs-gps",
      automation: "mdi:robot",
      script: "mdi:script-text",
      scene: "mdi:palette",
      vacuum: "mdi:robot-vacuum",
      humidifier: "mdi:air-humidifier",
      water_heater: "mdi:water-boiler",
      alarm_control_panel: "mdi:shield-home",
      input_boolean: "mdi:toggle-switch",
      input_number: "mdi:numeric",
      input_select: "mdi:format-list-bulleted",
      input_text: "mdi:form-textbox",
      timer: "mdi:timer-outline",
      group: "mdi:group",
      weather: "mdi:weather-partly-cloudy",
      sun: "mdi:white-balance-sunny",
      update: "mdi:update",
    };
    return byDomain[d] || "mdi:checkbox-blank-circle-outline";
  }

  _hydrateRelatedIconSlots(container) {
    if (!this._hass || !container) return;
    void this._ensureEntityRegistryCache();
    for (const slot of container.querySelectorAll(".related-icon-slot")) {
      const deviceId = String(slot.getAttribute("data-device-id") || "").trim();
      const entityId = String(slot.getAttribute("data-entity-id") || "").trim();
      slot.replaceChildren();
      if (entityId) {
        const iconEl = this._createEntityIconElement(entityId);
        if (iconEl) {
          slot.appendChild(iconEl);
          continue;
        }
      }
      if (deviceId && customElements.get("ha-device-icon")) {
        const devIcon = document.createElement("ha-device-icon");
        devIcon.hass = this._hass;
        devIcon.deviceId = deviceId;
        slot.appendChild(devIcon);
      }
    }
    if (!customElements.get("state-icon") && !this._iconHydrateRetry && container.isConnected) {
      this._iconHydrateRetry = requestAnimationFrame(() => {
        this._iconHydrateRetry = null;
        if (customElements.get("state-icon") && container.isConnected) {
          this._hydrateRelatedIconSlots(container);
        }
      });
    }
  }

  async _ensureRelatedVisibilityCatalog() {
    if (!this._relatedVisibilityCatalog && !this._relatedVisibilityLoading) {
      await this._loadRelatedVisibilityCatalog(false);
    } else {
      this._scheduleRelatedVisibilityRender(true);
    }
  }

  _relatedGroupByDeviceId(deviceId) {
    return this._relatedVisibilityCatalogByDeviceId.get(String(deviceId || "").trim()) || null;
  }

  _invalidateRelatedAggregateIndex() {
    this._relatedAggregateIndex = null;
  }

  _relatedAggregateIndexForDevice(deviceEntitySet) {
    if (!this._relatedAggregateIndex) {
      const index = new Map();
      for (const [stateId, st] of Object.entries(this._hass?.states || {})) {
        const aggregateId = String(stateId || "").trim().toLowerCase();
        if (!aggregateId || aggregateId.includes(" ") || !aggregateId.includes(".")) continue;
        const membersRaw = st?.attributes?.entity_id;
        const members = Array.isArray(membersRaw)
          ? membersRaw
          : typeof membersRaw === "string"
          ? membersRaw.split(",")
          : [];
        if (!members.length) continue;
        for (const member of members) {
          const memberId = String(member || "").trim().toLowerCase();
          if (!memberId) continue;
          if (!index.has(memberId)) index.set(memberId, new Set());
          index.get(memberId).add(aggregateId);
        }
      }
      this._relatedAggregateIndex = index;
    }
    const out = new Set();
    for (const entityId of deviceEntitySet) {
      for (const aggregateId of this._relatedAggregateIndex.get(entityId) || []) {
        out.add(aggregateId);
      }
    }
    return out;
  }

  _scheduleRelatedVisibilityRender(immediate = false) {
    if (this._mainTab !== "related") return;
    if (immediate) {
      if (this._relatedRenderFrame != null) {
        cancelAnimationFrame(this._relatedRenderFrame);
        this._relatedRenderFrame = null;
      }
      this._renderRelatedVisibilityView();
      return;
    }
    if (this._relatedRenderFrame != null) return;
    this._relatedRenderFrame = requestAnimationFrame(() => {
      this._relatedRenderFrame = null;
      if (this._mainTab !== "related") return;
      this._renderRelatedVisibilityView();
    });
  }

  _toggleRelatedSectionDrawer(sectionId) {
    const id = String(sectionId || "").trim();
    if (!id) return;
    if (this._relatedVisibilityExpandedDevices.has(id)) {
      this._relatedVisibilityExpandedDevices.delete(id);
    } else {
      this._relatedVisibilityExpandedDevices.add(id);
    }
    this._scheduleRelatedVisibilityRender(true);
  }

  async _toggleRelatedDeviceDrawer(deviceId) {
    const group = this._relatedGroupByDeviceId(deviceId);
    if (!group) return;
    if (this._relatedVisibilityExpandedDevices.has(deviceId)) {
      this._relatedVisibilityExpandedDevices.delete(deviceId);
      this._scheduleRelatedVisibilityRender(true);
      return;
    }
    this._relatedVisibilityExpandedDevices.add(deviceId);
    this._scheduleRelatedVisibilityRender(true);
    await this._ensureRelatedDeviceCandidates(group);
  }

  async _onRelatedDeviceCheckboxChange(deviceId, checked) {
    const group = this._relatedGroupByDeviceId(deviceId);
    if (!group) return;
    if (checked) {
      this._relatedVisibilityExpandedDevices.add(deviceId);
      this._devicesSwitchPending.set(deviceId, true);
      try {
        await this._ensureRelatedDeviceCandidates(group);
      } finally {
        this._devicesSwitchPending.delete(deviceId);
      }
    }
    this._setDeviceSelection(group, checked);
    this._syncRelatedDeviceCheckboxStates();
    this._markRelatedVisibilityChanged();
    this._scheduleRelatedVisibilityRender(true);
  }

  _onRelatedEntityCheckboxChange(deviceId, id, checked) {
    if (!id) return;
    if (id.startsWith("automation.")) {
      if (deviceId) this._relatedVisibilityEnabledDevices.add(deviceId);
      if (checked) {
        this._relatedVisibilityAutomationExcludes.delete(id);
        this._relatedVisibilitySelected.add(id);
      } else {
        this._relatedVisibilityAutomationExcludes.add(id);
        this._relatedVisibilitySelected.delete(id);
      }
    } else if (checked) {
      this._relatedVisibilitySelected.add(id);
      if (deviceId) this._relatedVisibilityEnabledDevices.add(deviceId);
    } else {
      this._relatedVisibilitySelected.delete(id);
    }
    this._ensureRelatedPrimaryForDevice(deviceId);
    this._syncRelatedDeviceCheckboxStates();
    this._markRelatedVisibilityChanged();
    this._scheduleRelatedVisibilityRender();
  }

  _onHelperEntityCheckboxChange(entityId, checked) {
    if (!this._isHelperEntityId(entityId)) return;
    if (checked) {
      this._helperVisibilitySelected.add(entityId);
    } else {
      this._helperVisibilitySelected.delete(entityId);
    }
    this._markRelatedVisibilityChanged();
    this._scheduleRelatedVisibilityRender(true);
  }

  async _asyncFetchDeviceGroupCatalog() {
    if (this._deviceGroupCatalog) {
      return this._deviceGroupCatalog;
    }
    const deviceRegistryRaw = await this._call("config/device_registry/list");
    const deviceRegistry = Array.isArray(deviceRegistryRaw) ? deviceRegistryRaw : [];
    const deviceParentById = new Map();
    const deviceChildrenById = new Map();
    const deviceNameById = new Map();
    const deviceAreaById = new Map();
    for (const row of deviceRegistry) {
      const id = String(row?.id || "").trim();
      if (!id) continue;
      deviceAreaById.set(id, String(row?.area_id || "").trim());
      const via = String(row?.via_device_id || "").trim();
      if (via) {
        deviceParentById.set(id, via);
        if (!deviceChildrenById.has(via)) deviceChildrenById.set(via, []);
        deviceChildrenById.get(via).push(id);
      }
      const byUser = String(row?.name_by_user || "").trim();
      const name = String(row?.name || "").trim();
      deviceNameById.set(id, byUser || name || id);
    }
    const normalizeDeviceName = (value) =>
      String(value || "")
        .toLowerCase()
        .replace(/[^a-z0-9]+/g, "");
    const isLikelySamePhysicalDevice = (a, b) => {
      if (!a || !b) return false;
      if (a === b) return true;
      return a.startsWith(b) || b.startsWith(a);
    };

    const registryRaw = await this._call("config/entity_registry/list");
    const registry = Array.isArray(registryRaw) ? registryRaw : [];
    const byEntity = new Map();
    const byDevice = new Map();
    for (const row of registry) {
      const id = String(row?.entity_id || "").trim().toLowerCase();
      if (!id) continue;
      if (row?.disabled_by) continue;
      byEntity.set(id, row);
      const deviceId = String(row?.device_id || "").trim();
      if (!deviceId) continue;
      if (!byDevice.has(deviceId)) byDevice.set(deviceId, []);
      byDevice.get(deviceId).push(id);
    }

    const excludedSourceDomains = new Set([
      "automation",
      "scene",
      "script",
      "person",
      "zone",
      "sun",
      "device_tracker",
      "update",
    ]);

    const deviceGroups = [];
    for (const [deviceId, deviceEntityIds] of byDevice.entries()) {
      const mergedEntitySet = new Set(deviceEntityIds);
      const selfName = normalizeDeviceName(deviceNameById.get(deviceId) || deviceId);
      const linkedDeviceIds = new Set();
      const parent = String(deviceParentById.get(deviceId) || "").trim();
      if (parent) linkedDeviceIds.add(parent);
      for (const childId of deviceChildrenById.get(deviceId) || []) {
        linkedDeviceIds.add(String(childId || "").trim());
      }
      for (const linkedId of linkedDeviceIds) {
        const linkedName = normalizeDeviceName(deviceNameById.get(linkedId) || linkedId);
        if (!isLikelySamePhysicalDevice(selfName, linkedName)) continue;
        for (const eid of byDevice.get(linkedId) || []) mergedEntitySet.add(eid);
      }
      const mergedEntityIds = [...mergedEntitySet];
      const sourceEntityIds = mergedEntityIds.filter((id) => {
        const domain = String(id || "").split(".", 1)[0];
        return !excludedSourceDomains.has(domain);
      });
      if (!sourceEntityIds.length) continue;
      deviceGroups.push({
        device_id: deviceId,
        device_name: deviceNameById.get(deviceId) || deviceId,
        // The device's room in Home Assistant, for the Devices page's groups.
        area_id: deviceAreaById.get(deviceId) || "",
        source_entity_ids: [...sourceEntityIds],
        device_entity_ids: mergedEntityIds,
      });
    }

    const objectIdOf = (entityId) => {
      const id = String(entityId || "").trim().toLowerCase();
      const dot = id.indexOf(".");
      return dot >= 0 ? id.slice(dot + 1) : "";
    };
    const updateStem = (entityId) => {
      const oid = objectIdOf(entityId);
      return oid.replace(/_update$/i, "").trim();
    };
    const isLikelySameEntityStem = (a, b) => {
      if (!a || !b) return false;
      return a === b || a.startsWith(b) || b.startsWith(a);
    };
    const findBestGroupForUpdate = (updateId) => {
      const stem = updateStem(updateId);
      if (!stem) return null;
      let winner = null;
      let winnerScore = -1;
      for (const group of deviceGroups) {
        const ids = Array.isArray(group?.device_entity_ids) ? group.device_entity_ids : [];
        let score = 0;
        for (const eid of ids) {
          const domain = String(eid || "").split(".", 1)[0];
          if (domain === "update") continue;
          const oid = objectIdOf(eid);
          if (!oid) continue;
          if (oid === stem) {
            score = Math.max(score, 100);
          } else if (isLikelySameEntityStem(oid, stem)) {
            score = Math.max(score, 70);
          }
        }
        if (score > winnerScore) {
          winnerScore = score;
          winner = group;
        }
      }
      return winnerScore > 0 ? winner : null;
    };
    for (const updateId of byEntity.keys()) {
      if (!String(updateId).startsWith("update.")) continue;
      const target = findBestGroupForUpdate(updateId);
      if (!target) continue;
      if (!Array.isArray(target.device_entity_ids)) target.device_entity_ids = [];
      if (!target.device_entity_ids.includes(updateId)) {
        target.device_entity_ids.push(updateId);
      }
    }

    deviceGroups.sort((a, b) => {
      const n = String(a.device_name || "").localeCompare(String(b.device_name || ""));
      if (n !== 0) return n;
      return String(a.device_id || "").localeCompare(String(b.device_id || ""));
    });

    this._deviceGroupCatalog = deviceGroups;
    return deviceGroups;
  }

  async _loadRelatedVisibilityCatalog(force) {
    if (!this._hass || this._relatedVisibilityLoading) return;
    if (this._relatedVisibilityCatalog && !force) {
      this._scheduleRelatedVisibilityRender(true);
      return;
    }
    this._relatedVisibilityLoading = true;
    this._relatedVisibilityReady = false;
    this._invalidateRelatedAggregateIndex();
    this._syncRelatedVisibilityChrome();
    this._syncError();
    try {
      if (force) this._deviceGroupCatalog = null;
      // What is shown today comes from the People payload; without it every
      // switch would read off and the next save would empty the app's list.
      await this._awaitDashboardForDevices();
      const rawGroups = await this._asyncFetchDeviceGroupCatalog();
      const deviceGroups = rawGroups.map((group) => ({
        ...group,
        candidates: null,
      }));

      this._relatedVisibilityCatalog = deviceGroups;
      this._relatedVisibilityCatalogByDeviceId = new Map(
        deviceGroups.map((group) => [String(group?.device_id || "").trim(), group])
      );
      const currentAllowlist = Array.isArray(
        this._dashboard?.integration?.related_entities_allowlist
      )
        ? this._dashboard.integration.related_entities_allowlist
        : [];
      const normalizedAllowlist = currentAllowlist
        .map((id) => String(id || "").trim().toLowerCase())
        .filter(Boolean);
      this._relatedVisibilitySelected = new Set(normalizedAllowlist);
      const currentPrimaryMap =
        this._dashboard?.integration?.related_primary_entity_by_device_id;
      this._relatedPrimaryEntityByDeviceId = new Map(
        currentPrimaryMap && typeof currentPrimaryMap === "object"
          ? Object.entries(currentPrimaryMap)
              .map(([deviceId, entityId]) => [
                String(deviceId || "").trim(),
                String(entityId || "").trim().toLowerCase(),
              ])
              .filter(([deviceId, entityId]) => deviceId && entityId.includes("."))
          : []
      );
      const currentEnabledDevices = Array.isArray(
        this._dashboard?.integration?.related_enabled_device_ids
      )
        ? this._dashboard.integration.related_enabled_device_ids
        : [];
      const normalizedEnabledDevices = currentEnabledDevices
        .map((id) => String(id || "").trim())
        .filter(Boolean);
      if (normalizedEnabledDevices.length > 0) {
        this._relatedVisibilityEnabledDevices = new Set(normalizedEnabledDevices);
      } else {
        // Backward compat: infer enabled devices from legacy allowlisted candidates.
        const inferred = new Set();
        for (const group of deviceGroups) {
          const candidates = Array.isArray(group?.device_entity_ids)
            ? group.device_entity_ids
            : [];
          if (
            candidates.some((id) =>
              this._relatedVisibilitySelected.has(String(id || "").trim().toLowerCase())
            )
          ) {
            inferred.add(String(group?.device_id || "").trim());
          }
        }
        this._relatedVisibilityEnabledDevices = inferred;
      }
      const currentAutomationExcludes = Array.isArray(
        this._dashboard?.integration?.related_automations_excludelist
      )
        ? this._dashboard.integration.related_automations_excludelist
        : [];
      this._relatedVisibilityAutomationExcludes = new Set(
        currentAutomationExcludes
          .map((id) => String(id || "").trim().toLowerCase())
          .filter((id) => id.startsWith("automation."))
      );
      for (const excludedId of this._relatedVisibilityAutomationExcludes) {
        this._relatedVisibilitySelected.delete(excludedId);
      }
      const currentHelpersAllowlist = Array.isArray(
        this._dashboard?.integration?.helpers_visible_allowlist
      )
        ? this._dashboard.integration.helpers_visible_allowlist
        : [];
      this._helperVisibilitySelected = new Set(
        currentHelpersAllowlist
          .map((id) => String(id || "").trim().toLowerCase())
          .filter((id) => this._isHelperEntityId(id))
      );
      this._helperVisibilityCatalog = this._helperVisibilityCandidates();
      // Always open with drawers collapsed; lazy-load children only on explicit expand.
      this._relatedVisibilityExpandedDevices = new Set();
      this._relatedVisibilityLoadingDevices = new Set();
      this._relatedVisibilityDirty = false;
      this._relatedManualEntitiesTouched = false;
      this._syncRelatedManualEntitiesForm();
      this._relatedVisibilityReady = Boolean(this._dashboard?.integration);
      this._error = this._relatedVisibilityReady
        ? ""
        : "Finest could not read what the app shows now, so changes here are not saved. Select Refresh.";
    } catch (e) {
      this._error = String(e?.message || e);
      this._relatedVisibilityCatalog = null;
      this._relatedVisibilityCatalogByDeviceId = new Map();
    } finally {
      this._relatedVisibilityLoading = false;
      this._syncRelatedVisibilityChrome();
      this._syncError();
      if (this._mainTab === "related") this._scheduleRelatedVisibilityRender(true);
    }
  }

  async _ensureRelatedDeviceCandidates(group) {
    if (!this._hass || !group) return;
    if (Array.isArray(group?.candidates)) return;
    const deviceId = String(group?.device_id || "").trim();
    if (!deviceId || this._relatedVisibilityLoadingDevices.has(deviceId)) return;
    this._relatedVisibilityLoadingDevices.add(deviceId);
    if (this._mainTab === "related") this._scheduleRelatedVisibilityRender(true);
    try {
      const candidateSet = new Set();
      const deviceEntities = Array.isArray(group?.device_entity_ids)
        ? group.device_entity_ids
        : [];
      const deviceEntitySet = new Set(
        deviceEntities.map((id) => String(id || "").trim().toLowerCase()).filter(Boolean)
      );
      for (const rawId of deviceEntities) {
        const id = String(rawId || "").trim().toLowerCase();
        if (id) candidateSet.add(id);
      }
      for (const aggregateId of this._relatedAggregateIndexForDevice(deviceEntitySet)) {
        candidateSet.add(aggregateId);
      }
      const mergeSearchRelated = (payload, sourceId) => {
        if (!payload || typeof payload !== "object") return;
        for (const ids of Object.values(payload)) {
          if (!Array.isArray(ids)) continue;
          for (const rawId of ids) {
            const id = String(rawId || "").trim().toLowerCase();
            if (!id || id === sourceId || !id.includes(".")) continue;
            const domain = id.split(".", 1)[0];
            if (domain !== "automation" && domain !== "scene" && domain !== "group") continue;
            candidateSet.add(id);
          }
        }
      };
      const sourceIds = Array.isArray(group?.source_entity_ids) ? group.source_entity_ids : [];
      const relatedPayloads = await Promise.all([
        ...sourceIds.map(async (sourceId) => {
          try {
            return {
              sourceId,
              payload: await this._call("search/related", {
                item_type: "entity",
                item_id: sourceId,
              }),
            };
          } catch {
            return { sourceId, payload: null };
          }
        }),
        (async () => {
          try {
            return {
              sourceId: "",
              payload: await this._call("search/related", {
                item_type: "device",
                item_id: deviceId,
              }),
            };
          } catch {
            return { sourceId: "", payload: null };
          }
        })(),
      ]);
      for (const { sourceId, payload } of relatedPayloads) {
        mergeSearchRelated(payload, sourceId);
      }

      group.candidates = [...candidateSet]
        .map((id) => ({
          entity_id: id,
          friendly_name: this._friendlyNameForEntity(id),
        }))
        .sort((a, b) => {
          const n = a.friendly_name.localeCompare(b.friendly_name);
          if (n !== 0) return n;
          return a.entity_id.localeCompare(b.entity_id);
        });
    } finally {
      this._relatedVisibilityLoadingDevices.delete(deviceId);
      if (this._mainTab === "related") this._scheduleRelatedVisibilityRender(true);
    }
  }

  _relatedDeviceSelectionState(group) {
    const deviceId = String(group?.device_id || "").trim();
    if (!deviceId || !this._relatedVisibilityEnabledDevices.has(deviceId)) return "none";
    const candidates = Array.isArray(group?.candidates) ? group.candidates : [];
    if (!candidates.length) return "all";
    let nonAutomationTotal = 0;
    let nonAutomationSelected = 0;
    for (const cand of candidates) {
      const id = String(cand?.entity_id || "").trim().toLowerCase();
      if (!id) continue;
      if (id.startsWith("automation.")) {
        continue;
      }
      nonAutomationTotal += 1;
      if (this._relatedVisibilitySelected.has(id)) nonAutomationSelected += 1;
    }
    // Device-enabled state should not become indeterminate just because automations
    // were excluded; only explicit non-automation child toggles affect parent tri-state.
    if (nonAutomationTotal <= 0) return "all";
    if (nonAutomationSelected <= 0) return "none";
    if (nonAutomationSelected >= nonAutomationTotal) return "all";
    return "partial";
  }

  _relatedDeviceSelectionCounts(group) {
    const deviceId = String(group?.device_id || "").trim();
    const enabled = deviceId && this._relatedVisibilityEnabledDevices.has(deviceId);
    const rawCandidates = Array.isArray(group?.candidates)
      ? group.candidates.map((cand) => String(cand?.entity_id || ""))
      : Array.isArray(group?.device_entity_ids)
      ? group.device_entity_ids
      : [];
    let selected = 0;
    let total = 0;
    for (const rawId of rawCandidates) {
      const id = String(rawId || "").trim().toLowerCase();
      if (!id) continue;
      total += 1;
      if (id.startsWith("automation.")) {
        if (enabled && !this._relatedVisibilityAutomationExcludes.has(id)) selected += 1;
        continue;
      }
      if (this._relatedVisibilitySelected.has(id)) selected += 1;
    }
    return { selected, total };
  }

  _setDeviceSelection(group, enabled) {
    const deviceId = String(group?.device_id || "").trim();
    if (!deviceId) return;
    if (!enabled) {
      this._relatedVisibilityEnabledDevices.delete(deviceId);
      this._relatedPrimaryEntityByDeviceId.delete(deviceId);
    } else {
      this._relatedVisibilityEnabledDevices.add(deviceId);
    }
    const candidates = Array.isArray(group?.candidates)
      ? group.candidates
      : Array.isArray(group?.device_entity_ids)
      ? group.device_entity_ids.map((id) => ({ entity_id: id }))
      : [];
    for (const cand of candidates) {
      const id = String(cand?.entity_id || "").trim().toLowerCase();
      if (!id) continue;
      if (id.startsWith("automation.")) {
        if (!enabled) {
          this._relatedVisibilitySelected.delete(id);
        } else if (!this._relatedVisibilityAutomationExcludes.has(id)) {
          this._relatedVisibilitySelected.add(id);
        }
        continue;
      }
      if (!enabled) {
        this._relatedVisibilitySelected.delete(id);
        continue;
      }
    }
    if (enabled) {
      const hasAutomation = candidates.some((cand) =>
        String(cand?.entity_id || "").trim().toLowerCase().startsWith("automation.")
      );
      if (!hasAutomation) {
        for (const cand of candidates) {
          const id = String(cand?.entity_id || "").trim().toLowerCase();
          if (id && !id.startsWith("automation.")) this._relatedVisibilitySelected.add(id);
        }
      }
      this._ensureRelatedPrimaryForDevice(deviceId, group);
    }
  }

  _relatedPrimaryRank(entityId, candidate = null) {
    const id = String(entityId || "").trim().toLowerCase();
    const domain = id.includes(".") ? id.split(".", 1)[0] : "";
    const priorities = {
      cover: 0,
      light: 1,
      climate: 2,
      alarm_control_panel: 3,
      lock: 4,
      fan: 5,
      media_player: 6,
      camera: 7,
      switch: 8,
      input_boolean: 9,
      binary_sensor: 20,
      sensor: 21,
      update: 40,
      button: 40,
      event: 40,
      select: 40,
      number: 40,
      text: 40,
    };
    const diagnosticClasses = new Set([
      "battery",
      "current",
      "energy",
      "power",
      "signal_strength",
      "timestamp",
      "voltage",
    ]);
    const deviceClass = String(candidate?.device_class || "").trim().toLowerCase();
    return [
      diagnosticClasses.has(deviceClass) ? 1 : 0,
      Object.prototype.hasOwnProperty.call(priorities, domain) ? priorities[domain] : 15,
      id,
    ];
  }

  _ensureRelatedPrimaryForDevice(deviceId, suppliedGroup = null) {
    const did = String(deviceId || "").trim();
    if (!did || !this._relatedVisibilityEnabledDevices.has(did)) {
      if (did) this._relatedPrimaryEntityByDeviceId.delete(did);
      return "";
    }
    const group = suppliedGroup || this._relatedGroupByDeviceId(did);
    const candidates = Array.isArray(group?.candidates)
      ? group.candidates
      : Array.isArray(group?.device_entity_ids)
      ? group.device_entity_ids.map((entityId) => ({ entity_id: entityId }))
      : [];
    const candidateIds = new Set(
      candidates
        .map((candidate) => String(candidate?.entity_id || "").trim().toLowerCase())
        .filter(Boolean)
    );
    // Light groups / aggregates are injected into drawer candidates, but may be
    // missing when the drawer was never expanded. Still honor an allowlisted
    // aggregate that contains this device's entities so save keeps user choice.
    const deviceEntitySet = new Set(
      (Array.isArray(group?.device_entity_ids) ? group.device_entity_ids : [])
        .map((entityId) => String(entityId || "").trim().toLowerCase())
        .filter(Boolean)
    );
    for (const aggregateId of this._relatedAggregateIndexForDevice(deviceEntitySet)) {
      if (this._relatedVisibilitySelected.has(aggregateId)) {
        candidateIds.add(aggregateId);
      }
    }
    const selected = [...candidateIds]
      .filter(
        (id) => id && !id.startsWith("automation.") && this._relatedVisibilitySelected.has(id)
      )
      .map((entityId) => ({ entity_id: entityId }));
    const selectedIds = new Set(
      selected.map((candidate) => String(candidate?.entity_id || "").trim().toLowerCase())
    );
    const current = String(this._relatedPrimaryEntityByDeviceId.get(did) || "")
      .trim()
      .toLowerCase();
    if (selectedIds.has(current)) {
      const hasAlarm = [...selectedIds].some((id) =>
        id.startsWith("alarm_control_panel.")
      );
      if (!(hasAlarm && !current.startsWith("alarm_control_panel."))) {
        return current;
      }
    }
    selected.sort((a, b) => {
      const ar = this._relatedPrimaryRank(a?.entity_id, a);
      const br = this._relatedPrimaryRank(b?.entity_id, b);
      for (let i = 0; i < ar.length; i += 1) {
        if (ar[i] < br[i]) return -1;
        if (ar[i] > br[i]) return 1;
      }
      return 0;
    });
    const next = String(selected[0]?.entity_id || "").trim().toLowerCase();
    if (next) {
      this._relatedPrimaryEntityByDeviceId.set(did, next);
    } else {
      this._relatedPrimaryEntityByDeviceId.delete(did);
    }
    return next;
  }

  _syncRelatedDeviceCheckboxStates() {
    const root = this._root();
    const box = root?.getElementById("related-root");
    if (!box) return;
    // "Shown in the app" switches: on while anything of the device is ticked.
    for (const cb of box.querySelectorAll(
      "input[type='checkbox'][data-related-device-id]:not([data-related-entity-id])"
    )) {
      const deviceId = String(cb.getAttribute("data-related-device-id") || "").trim();
      if (!deviceId) continue;
      const group = this._relatedGroupByDeviceId(deviceId);
      if (!group) continue;
      cb.checked = this._relatedDeviceSelectionState(group) !== "none";
    }
  }

  _manualEntityIdsForAvailability() {
    return String(this._relatedManualEntitiesText || "")
      .split(/\r?\n/)
      .map((line) => String(line || "").trim().toLowerCase())
      .filter((id) => id && id.includes(".") && !id.startsWith("#"));
  }

  _removeManualEntityLine(entityId) {
    const id = String(entityId || "").trim().toLowerCase();
    if (!id) return false;
    const raw = String(this._relatedManualEntitiesText || "");
    const lines = raw.split(/\r?\n/).filter((line) => String(line || "").trim());
    const kept = lines.filter((line) => String(line || "").trim().toLowerCase() !== id);
    if (kept.length === lines.length) return false;
    this._relatedManualEntitiesText = kept.join("\n");
    this._relatedManualEntitiesTouched = true;
    return true;
  }

  /** Why `id` cannot go on the Things with no device list, or "". */
  _manualEntityProblem(id) {
    if (!id) return "Enter an entity ID, such as media_player.kitchen.";
    if (!/^[a-z0-9_]+\.[a-z0-9_]+$/.test(id)) {
      return "That is not an entity ID. They look like media_player.kitchen.";
    }
    if (!this._hass?.states?.[id]) return "Home Assistant has no entity with this ID.";
    if (this._manualEntityIdsForAvailability().includes(id)) return "It is on the list already.";
    return "";
  }

  _addManualEntityFromInput() {
    const input = this._root()?.getElementById("related-add-input");
    const id = String(input?.value ?? this._devicesAddDraft ?? "").trim().toLowerCase();
    const problem = this._manualEntityProblem(id);
    if (problem) {
      this._devicesAddError = problem;
      this._devicesAddDraft = String(input?.value || "");
      this._scheduleRelatedVisibilityRender(true);
      this._root()?.getElementById("related-add-input")?.focus();
      return;
    }
    const lines = String(this._relatedManualEntitiesText || "")
      .split(/\r?\n/)
      .filter((line) => String(line || "").trim());
    lines.push(id);
    this._relatedManualEntitiesText = lines.join("\n");
    this._relatedManualEntitiesTouched = true;
    this._devicesAddError = "";
    this._devicesAddDraft = "";
    this._markRelatedVisibilityChanged();
    this._scheduleRelatedVisibilityRender(true);
    // Stay open for the next one.
    this._root()?.getElementById("related-add-input")?.focus();
  }

  _visibleRelatedEntityIds() {
    const visible = new Set();
    for (const group of this._relatedVisibilityCatalog || []) {
      for (const rawId of group?.device_entity_ids || []) {
        const id = String(rawId || "").trim().toLowerCase();
        if (id) visible.add(id);
      }
      for (const cand of group?.candidates || []) {
        const id = String(cand?.entity_id || "").trim().toLowerCase();
        if (id) visible.add(id);
      }
    }
    for (const id of this._helperVisibilityCatalog || []) {
      visible.add(String(id || "").trim().toLowerCase());
    }
    return visible;
  }

  _orphanAllowlistEntityIds() {
    const visible = this._visibleRelatedEntityIds();
    const manual = new Set(this._manualEntityIdsForAvailability());
    const orphans = new Set();
    for (const id of this._relatedVisibilitySelected || []) {
      const normalized = String(id || "").trim().toLowerCase();
      if (!normalized || visible.has(normalized) || manual.has(normalized)) continue;
      orphans.add(normalized);
    }
    for (const id of this._helperVisibilitySelected || []) {
      const normalized = String(id || "").trim().toLowerCase();
      if (!normalized || visible.has(normalized)) continue;
      orphans.add(normalized);
    }
    return [...orphans].sort();
  }

  _removeAllowedEntityFromSettings(entityId) {
    const id = String(entityId || "").trim().toLowerCase();
    if (!id) return false;
    let changed = false;
    if (this._removeManualEntityLine(id)) changed = true;
    if (this._relatedVisibilitySelected.has(id)) {
      this._relatedVisibilitySelected.delete(id);
      changed = true;
    }
    if (this._helperVisibilitySelected.has(id)) {
      this._helperVisibilitySelected.delete(id);
      changed = true;
    }
    if (id.startsWith("automation.") && !this._relatedVisibilityAutomationExcludes.has(id)) {
      this._relatedVisibilityAutomationExcludes.add(id);
      changed = true;
    }
    if (!changed) return false;
    this._syncRelatedDeviceCheckboxStates();
    this._markRelatedVisibilityChanged();
    this._scheduleRelatedVisibilityRender(true);
    return true;
  }

  _removeAllMissingAllowedEntities() {
    const missing = this._missingAllowedEntityIds();
    if (!missing.size) return;
    let changed = false;
    for (const entityId of missing) {
      if (this._removeAllowedEntityFromSettings(entityId)) changed = true;
    }
    if (changed) this._syncRelatedVisibilityChrome();
  }

  _entityAvailabilityIssue(entityId) {
    const id = String(entityId || "").trim().toLowerCase();
    if (!id) return null;
    const live = this._hass?.states?.[id];
    if (!live) return "missing";
    const state = String(live.state || "").trim().toLowerCase();
    if (state === "unavailable") return "unavailable";
    if (state === "unknown") return "unknown";
    return null;
  }

  _allowedEntityIdsForAvailability() {
    const out = new Set();
    for (const id of this._relatedVisibilitySelected || []) {
      out.add(String(id || "").trim().toLowerCase());
    }
    for (const id of this._helperVisibilitySelected || []) {
      out.add(String(id || "").trim().toLowerCase());
    }
    for (const id of this._manualEntityIdsForAvailability()) {
      out.add(id);
    }
    const enabledDevices = this._relatedVisibilityEnabledDevices || new Set();
    const excludes = this._relatedVisibilityAutomationExcludes || new Set();
    const registry = this._entityRegistryCache;
    if (registry instanceof Map && enabledDevices.size > 0) {
      for (const [entityId, row] of registry.entries()) {
        const eid = String(entityId || "").trim().toLowerCase();
        if (!eid.startsWith("automation.")) continue;
        const did = String(row?.device_id || "").trim();
        if (!enabledDevices.has(did)) continue;
        if (excludes.has(eid)) continue;
        out.add(eid);
      }
    }
    return out;
  }

  _collectAllowlistAvailabilityIssues() {
    const orphanIds = new Set(this._orphanAllowlistEntityIds());
    const issues = [];
    for (const entityId of this._allowedEntityIdsForAvailability()) {
      if (orphanIds.has(entityId)) continue;
      const issue = this._entityAvailabilityIssue(entityId);
      if (!issue) continue;
      const live = this._hass?.states?.[entityId];
      const friendly =
        String(live?.attributes?.friendly_name || "").trim() ||
        this._friendlyNameForEntity(entityId) ||
        entityId;
      issues.push({ entity_id: entityId, issue, friendly_name: friendly });
    }
    issues.sort((a, b) => a.entity_id.localeCompare(b.entity_id));
    return issues;
  }

  _issueLabel(issue, long = false) {
    if (issue === "missing") return long ? "Missing from Home Assistant" : "Missing";
    if (issue === "unknown") return "Unknown";
    return "Unavailable";
  }

  /** Every entity a device row stands for: its own, plus the automations,
   * scenes and groups found once it was opened. */
  _devicesEntityIdsOf(group) {
    const out = new Set();
    for (const raw of group?.device_entity_ids || []) {
      const id = String(raw || "").trim().toLowerCase();
      if (id) out.add(id);
    }
    for (const cand of group?.candidates || []) {
      const id = String(cand?.entity_id || "").trim().toLowerCase();
      if (id) out.add(id);
    }
    return [...out];
  }

  /** The availability badges and flags on screen, refreshed in place when
   * Home Assistant's states change (no redraw, so typing is not disturbed). */
  _syncDevicesAvailability() {
    const box = this._root()?.getElementById("related-root");
    if (!box) return;
    const allowed = this._allowedEntityIdsForAvailability();
    for (const badge of box.querySelectorAll("[data-avail-device]")) {
      const key = String(badge.getAttribute("data-avail-device") || "");
      const ids =
        key === "__helpers__"
          ? this._helperVisibilityCatalog || []
          : key === "__orphans__"
            ? this._orphanAllowlistEntityIds()
            : this._devicesEntityIdsOf(this._relatedGroupByDeviceId(key));
      const issues = [];
      for (const id of ids) {
        if (!allowed.has(id)) continue;
        const issue = this._entityAvailabilityIssue(id);
        if (issue) {
          issues.push(`${this._friendlyNameForEntity(id)} (${id}): ${this._issueLabel(issue, true)}`);
        }
      }
      badge.hidden = issues.length === 0;
      if (issues.length) {
        badge.textContent = `${issues.length} not available`;
        badge.title = `Shown in the app but not available in Home Assistant right now:\n${issues.join("\n")}`;
      }
    }
    for (const flag of box.querySelectorAll("[data-avail-entity]")) {
      const issue = this._entityAvailabilityIssue(flag.getAttribute("data-avail-entity"));
      flag.hidden = !issue;
      if (issue) {
        const label = this._issueLabel(issue);
        flag.textContent = label;
        flag.title = `Home Assistant state: ${label}`;
      }
    }
  }

  _scheduleRelatedAvailabilityRefresh() {
    if (this._mainTab !== "related") return;
    if (this._relatedAvailabilityFrame != null) return;
    this._relatedAvailabilityFrame = requestAnimationFrame(() => {
      this._relatedAvailabilityFrame = null;
      if (this._mainTab !== "related") return;
      this._syncDevicesAvailability();
    });
  }

  /** Allowlisted entities Home Assistant no longer has: the ones "Remove all
   * missing" takes off the list. */
  _missingAllowedEntityIds() {
    return new Set([
      ...this._orphanAllowlistEntityIds().filter(
        (id) => this._entityAvailabilityIssue(id) === "missing"
      ),
      ...this._collectAllowlistAvailabilityIssues()
        .filter((row) => row.issue === "missing")
        .map((row) => row.entity_id),
    ]);
  }

  async _ensureDevicesAreas() {
    if (this._areas.length || this._areasLoading) return;
    await this._loadAreas();
    if (this._mainTab === "related") this._scheduleRelatedVisibilityRender(true);
  }

  _devicesAreaName(areaId) {
    const id = String(areaId || "");
    const row = (this._areas || []).find((a) => String(a?.area_id || a?.id || "") === id);
    return String(row?.name || this._hass?.areas?.[id]?.name || id);
  }

  _devicesEntityMatches(entityId, query) {
    const ent = this._findTranslationEntity(entityId);
    return [
      entityId,
      this._friendlyNameForEntity(entityId),
      ent?.ha_friendly_name,
      ent?.labels?.en,
      ent?.labels?.sr,
    ]
      .join(" ")
      .toLowerCase()
      .includes(query);
  }

  _devicesHasCustomName(entityId, locale) {
    const ent = this._findTranslationEntity(entityId);
    return Boolean(ent) && this._translationEntityHasCustomLabel(ent, locale);
  }

  _devicesDomId(id) {
    return String(id || "").replace(/[^a-zA-Z0-9_-]/g, "_");
  }

  _syncDevicesRoomFilter(catalog) {
    const select = this._root()?.getElementById("related-room-filter");
    if (!select) return;
    const keys = new Set(catalog.map((g) => String(g?.area_id || "") || "__none__"));
    const opts = [...keys]
      .filter((k) => k !== "__none__")
      .map((k) => [k, this._devicesAreaName(k)])
      .sort((a, b) => a[1].localeCompare(b[1], undefined, { sensitivity: "base" }));
    if (keys.has("__none__")) opts.push(["__none__", "No room"]);
    if (this._devicesRoom && !keys.has(this._devicesRoom)) this._devicesRoom = "";
    const html =
      '<option value="">All rooms</option>' +
      opts.map(([k, name]) => `<option value="${this._esc(k)}">${this._esc(name)}</option>`).join("");
    if (select._finestOptions !== html) {
      select.innerHTML = html;
      select._finestOptions = html;
    }
    select.value = this._devicesRoom;
  }

  /** One entity line: [control] icon name/id · name field · tile · [extra].
   * `control` is the visibility tick (or ""), `extra` the Default card choice
   * or a Remove button. */
  _devicesEntityRowMarkup(entityId, { label, control = "", extra = "", scope, allowed, locale, sort }) {
    const esc = (v) => this._esc(v);
    const eid = String(entityId || "").trim().toLowerCase();
    const ent = this._findTranslationEntity(eid);
    const shownLabel = label || this._friendlyNameForEntity(eid) || eid;
    const custom = ent && this._translationEntityHasCustomLabel(ent, locale);
    let nameCell = "";
    let tileCell = "";
    if (ent) {
      const value = String(ent.labels?.[locale] ?? "");
      const placeholder = String(ent.ha_friendly_name || this._friendlyNameForEntity(eid) || eid);
      const language = locale === "sr" ? "Serbian" : "English";
      const tile = this._translationTilePreview(ent, locale, sort);
      const sortWords =
        sort === "device" ? "by device type" : sort === "custom" ? "in its own order" : "by room";
      nameCell = `<input type="text" maxlength="128" class="devices-name-input" data-name-entity-id="${esc(eid)}" data-locale="${locale}" data-focus-key="name:${esc(scope)}:${esc(eid)}" value="${esc(value)}" placeholder="${esc(placeholder)}" aria-label="Name in ${language} for ${esc(shownLabel)}" autocomplete="off"${this._translationCanEdit ? "" : " disabled"} />`;
      tileCell = `<span class="devices-entity-tile" title="How its tile reads on the starting dashboard, sorted ${sortWords}"><span class="devices-tile-label">Tile</span><span class="devices-tile-text" title="${esc(tile)}">${esc(tile)}</span></span>`;
    } else if (this._translationCatalog) {
      // Names cover what the app may put on a dashboard: groups, zones, the
      // sun and helpers (unless on a dashboard) keep Home Assistant's.
      const nameable = scope !== "__helpers__" && !/^(group|zone|sun)\./.test(eid);
      const note =
        !nameable || allowed.has(eid) ? "Keeps its Home Assistant name" : "Show it in the app to name it";
      nameCell = `<span class="devices-name-na">${note}</span>`;
    }
    return `
      <div class="devices-entity" data-name-row="${esc(eid)}">
        <span class="devices-entity-control">${control}</span>
        <span class="related-icon-wrap related-icon-slot" data-entity-id="${esc(eid)}"></span>
        <span class="devices-entity-text">
          <span class="related-primary">${esc(shownLabel)} <span class="badge warn entity-availability-flag" data-avail-entity="${esc(eid)}" hidden></span> <span class="translation-custom-pill" title="Custom name set in Finest"${custom ? "" : " hidden"}>Custom</span></span>
          <span class="related-secondary">${esc(eid)}</span>
        </span>
        <span class="devices-entity-name">${nameCell}</span>
        ${tileCell}
        <span class="devices-entity-extra">${extra}</span>
      </div>`;
  }

  /** A device: one row (open/close, Shown in the app) and, when open, its
   * entities with the same ticks and Default card the list always had. */
  _devicesDeviceMarkup(group, ctx) {
    const esc = (v) => this._esc(v);
    const { shown, state, customIds, matchIds, filter, locale, sort, allowed } = ctx;
    const deviceId = String(group?.device_id || "");
    const deviceName = group?.device_name || deviceId;
    const expanded = this._relatedVisibilityExpandedDevices.has(deviceId);
    const counts = this._relatedDeviceSelectionCounts(group);
    const sourceIds = Array.isArray(group?.source_entity_ids) ? group.source_entity_ids : [];
    const hasLoadedCandidates = Array.isArray(group?.candidates);
    const candidates = hasLoadedCandidates ? group.candidates : [];
    const iconEntity = sourceIds[0] || candidates[0]?.entity_id || "";
    const bodyId = `devices-body-${this._devicesDomId(deviceId)}`;
    const facts = [`${counts.total} entit${counts.total === 1 ? "y" : "ies"}`];
    if (counts.selected > 0) facts.push(`${counts.selected} in the app`);
    if (customIds.length) {
      facts.push(`${customIds.length} custom name${customIds.length === 1 ? "" : "s"}`);
    }
    if (matchIds?.length) {
      const names = matchIds.slice(0, 2).map((id) => this._friendlyNameForEntity(id));
      facts.push(`matches ${names.join(", ")}${matchIds.length > 2 ? "…" : ""}`);
    }
    let body = "";
    if (expanded) {
      const enabled = this._relatedVisibilityEnabledDevices.has(deviceId);
      if (!hasLoadedCandidates || this._relatedVisibilityLoadingDevices.has(deviceId)) {
        body = '<div class="related-empty">Loading entities…</div>';
      } else if (!candidates.length) {
        body = '<div class="related-empty">No entities for this device.</div>';
      } else {
        const primaryEntityId = this._ensureRelatedPrimaryForDevice(deviceId, group);
        const notes = [];
        if (enabled && state === "none") {
          notes.push("Nothing on this device is ticked yet. Tick what the app should show.");
        }
        const unavailable = this._devicesEntityIdsOf(group).filter(
          (id) => allowed.has(id) && this._entityAvailabilityIssue(id)
        );
        if (unavailable.length) {
          notes.push(
            "Some of what is shown in the app is not available in Home Assistant right now. Untick what you no longer need."
          );
        }
        const rows = [];
        for (const cand of candidates) {
          const id = String(cand?.entity_id || "");
          const normalizedId = id.toLowerCase();
          if (filter === "custom" && !this._devicesHasCustomName(normalizedId, locale)) continue;
          if (matchIds && !matchIds.includes(normalizedId)) continue;
          const label = cand?.friendly_name || id;
          const isAutomation = normalizedId.startsWith("automation.");
          const checked = isAutomation
            ? enabled && !this._relatedVisibilityAutomationExcludes.has(normalizedId)
            : this._relatedVisibilitySelected.has(normalizedId);
          const control = `<input type="checkbox" data-related-entity-id="${esc(id)}" data-related-device-id="${esc(deviceId)}" data-focus-key="tick:${esc(deviceId)}:${esc(normalizedId)}" aria-label="Show ${esc(label)} in the app" title="Shown in the app"${checked ? " checked" : ""} />`;
          let extra = "";
          if (!isAutomation) {
            const canBePrimary = this._relatedVisibilitySelected.has(normalizedId);
            const isPrimary = canBePrimary && primaryEntityId === normalizedId;
            extra = `<label class="devices-default${isPrimary ? " on" : ""}" title="The card the app adds for this device">
                <input type="radio" name="related-primary-${esc(deviceId)}" data-related-primary-device-id="${esc(deviceId)}" data-related-primary-entity-id="${esc(id)}" data-focus-key="primary:${esc(deviceId)}:${esc(normalizedId)}" aria-label="Use ${esc(label)} as the default card"${isPrimary ? " checked" : ""}${canBePrimary ? "" : " disabled"} />
                <span>Default card</span>
              </label>`;
          }
          rows.push(
            this._devicesEntityRowMarkup(normalizedId, {
              label,
              control,
              extra,
              scope: deviceId,
              allowed,
              locale,
              sort,
            })
          );
        }
        body =
          notes.map((n) => `<p class="field-hint devices-note">${esc(n)}</p>`).join("") +
          (rows.length ? rows.join("") : '<div class="related-empty">Nothing here matches.</div>');
      }
    }
    return `
      <div class="devices-device${expanded ? " open" : ""}">
        <div class="devices-row">
          <button type="button" class="devices-row-main" data-related-toggle-device-id="${esc(deviceId)}" data-focus-key="toggle:${esc(deviceId)}" aria-expanded="${expanded ? "true" : "false"}" aria-controls="${bodyId}">
            <span class="devices-chevron" aria-hidden="true"></span>
            <span class="related-icon-wrap related-icon-slot" data-device-id="${esc(deviceId)}"${iconEntity ? ` data-entity-id="${esc(iconEntity)}"` : ""}></span>
            <span class="devices-row-text">
              <span class="related-primary">${esc(deviceName)}</span>
              <span class="related-secondary">${esc(facts.join(" · "))}</span>
            </span>
          </button>
          <span class="badge warn devices-avail" data-avail-device="${esc(deviceId)}" hidden></span>
          <label class="devices-switch">
            <input type="checkbox" role="switch" data-related-device-id="${esc(deviceId)}" data-focus-key="switch:${esc(deviceId)}" aria-label="Show ${esc(deviceName)} in the app"${shown ? " checked" : ""} />
            <span class="devices-switch-text">Shown in the app</span>
          </label>
        </div>
        <div class="devices-body" id="${bodyId}"${expanded ? "" : " hidden"}>${body}</div>
      </div>`;
  }

  _devicesManualGroupMarkup({ query, filter, locale, sort, allowed }) {
    if (filter === "hidden") return "";
    const esc = (v) => this._esc(v);
    let ids = this._manualEntityIdsForAvailability();
    if (filter === "custom") ids = ids.filter((id) => this._devicesHasCustomName(id, locale));
    if (query) ids = ids.filter((id) => this._devicesEntityMatches(id, query));
    const showAdd = !query && filter !== "custom";
    if (!ids.length && !showAdd) return "";
    const rows = ids.map((id) =>
      this._devicesEntityRowMarkup(id, {
        extra: `<button type="button" data-related-remove-entity-id="${esc(id)}" data-focus-key="remove:${esc(id)}" aria-label="Remove ${esc(this._friendlyNameForEntity(id))} from the app">Remove</button>`,
        scope: "__manual__",
        allowed,
        locale,
        sort,
      })
    );
    let add = "";
    if (showAdd) {
      if (this._devicesAddOpen) {
        const listed = new Set(this._manualEntityIdsForAvailability());
        const options = Object.keys(this._hass?.states || {})
          .filter((id) => !listed.has(id) && !this._entityRegistryEntry(id)?.device_id)
          .sort()
          .slice(0, 400)
          .map((id) => `<option value="${esc(id)}">${esc(this._friendlyNameForEntity(id))}</option>`)
          .join("");
        const error = this._devicesAddError || "";
        add = `
          <div class="devices-add">
            <div class="input-with-action">
              <input id="related-add-input" type="text" list="related-add-options" data-focus-key="add-input" value="${esc(this._devicesAddDraft || "")}" placeholder="media_player.snapcast_client_able" aria-label="Entity ID" autocomplete="off" spellcheck="false"${error ? ' aria-invalid="true" aria-describedby="related-add-error"' : ""} />
              <button type="button" class="primary" id="related-add-submit" data-focus-key="add-submit">Add</button>
              <button type="button" id="related-add-cancel" data-focus-key="add-cancel">Cancel</button>
            </div>
            <p class="field-hint warn" id="related-add-error" role="alert"${error ? "" : " hidden"}>${esc(error)}</p>
            <datalist id="related-add-options">${options}</datalist>
          </div>`;
      } else {
        add = `
          <div class="devices-add">
            <button type="button" class="link-like" id="related-add-open" data-focus-key="add-open">+ Add an entity without a device</button>
          </div>`;
      }
    }
    return `
      <section class="people-group devices-group">
        <h2>Things without a device <span class="count">${ids.length}</span></h2>
        <p class="field-hint">For entities that belong to no device in Home Assistant, such as Snapcast speakers. They always show in the app.</p>
        <div class="people-list devices-list">${rows.join("")}${add}</div>
      </section>`;
  }

  _devicesHelpersGroupMarkup({ query, filter, locale, sort, allowed }) {
    const helpers = this._helperVisibilityCatalog || [];
    if (!helpers.length) return "";
    const esc = (v) => this._esc(v);
    const selected = this._helperVisibilitySelected;
    let ids = helpers;
    if (filter === "shown") ids = ids.filter((id) => selected.has(id));
    if (filter === "hidden") ids = ids.filter((id) => !selected.has(id));
    if (filter === "custom") ids = ids.filter((id) => this._devicesHasCustomName(id, locale));
    const titleMatch = !query || "helpers toggles numbers timers groups".includes(query);
    if (!titleMatch) ids = ids.filter((id) => this._devicesEntityMatches(id, query));
    if (!ids.length) return "";
    const expanded = this._relatedVisibilityExpandedDevices.has("__helpers__");
    const shownCount = helpers.filter((id) => selected.has(id)).length;
    const facts = [`${shownCount} of ${helpers.length} in the app`];
    if (!titleMatch) facts.push(`${ids.length} matching`);
    const rows = expanded
      ? ids.map((id) => {
          const label = this._friendlyNameForEntity(id) || id;
          return this._devicesEntityRowMarkup(id, {
            label,
            control: `<input type="checkbox" data-helper-entity-id="${esc(id)}" data-focus-key="helper:${esc(id)}" aria-label="Show ${esc(label)} in the app" title="Shown in the app"${selected.has(id) ? " checked" : ""} />`,
            scope: "__helpers__",
            allowed,
            locale,
            sort,
          });
        })
      : [];
    return `
      <section class="people-group devices-group">
        <h2>Helpers <span class="count">${shownCount}</span></h2>
        <div class="people-list devices-list">
          <div class="devices-device${expanded ? " open" : ""}">
            <div class="devices-row">
              <button type="button" class="devices-row-main" data-related-toggle-device-id="__helpers__" data-focus-key="toggle:__helpers__" aria-expanded="${expanded ? "true" : "false"}" aria-controls="devices-body-helpers">
                <span class="devices-chevron" aria-hidden="true"></span>
                <span class="related-icon-wrap"><ha-icon icon="mdi:tune-variant"></ha-icon></span>
                <span class="devices-row-text">
                  <span class="related-primary">Toggles, numbers, timers and groups</span>
                  <span class="related-secondary">${esc(facts.join(" · "))}</span>
                </span>
              </button>
              <span class="badge warn devices-avail" data-avail-device="__helpers__" hidden></span>
            </div>
            <div class="devices-body" id="devices-body-helpers"${expanded ? "" : " hidden"}>${rows.join("")}</div>
          </div>
        </div>
      </section>`;
  }

  /** Allowlisted entities no device row stands for (automations related to
   * a device show under it once it was opened). Folded, as it always was. */
  _devicesOrphansGroupMarkup({ query, filter }) {
    if (filter === "hidden" || filter === "custom") return "";
    const esc = (v) => this._esc(v);
    const ids = this._orphanAllowlistEntityIds().filter((id) => !query || id.includes(query));
    if (!ids.length) return "";
    const missing = this._missingAllowedEntityIds().size;
    const expanded = this._relatedVisibilityExpandedDevices.has("__orphans__") || Boolean(query);
    const rows = expanded
      ? ids.map((id) => {
          const issue = this._entityAvailabilityIssue(id);
          const why = issue
            ? `Shown in the app, but not linked to a device (${this._issueLabel(issue, true)})`
            : "Shown in the app, but not linked to a device";
          return `
            <div class="devices-entity devices-entity-orphan">
              <span class="devices-entity-control"></span>
              <span class="related-icon-wrap related-icon-slot" data-entity-id="${esc(id)}"></span>
              <span class="devices-entity-text">
                <span class="related-primary">${esc(id)} <span class="badge warn entity-availability-flag" data-avail-entity="${esc(id)}" hidden></span></span>
                <span class="related-secondary">${esc(why)}</span>
              </span>
              <span class="devices-entity-extra"><button type="button" data-related-remove-entity-id="${esc(id)}" data-focus-key="remove:${esc(id)}" aria-label="Remove ${esc(id)} from the app">Remove</button></span>
            </div>`;
        })
      : [];
    const bulk =
      missing > 0
        ? `<button type="button" class="devices-row-action" data-related-remove-all-missing data-focus-key="remove-all-missing">Remove all missing (${missing})</button>`
        : "";
    return `
      <section class="people-group devices-group">
        <h2>Not on any device <span class="count">${ids.length}</span></h2>
        <div class="people-list devices-list">
          <div class="devices-device${expanded ? " open" : ""}">
            <div class="devices-row">
              <button type="button" class="devices-row-main" data-related-toggle-device-id="__orphans__" data-focus-key="toggle:__orphans__" aria-expanded="${expanded ? "true" : "false"}" aria-controls="devices-body-orphans">
                <span class="devices-chevron" aria-hidden="true"></span>
                <span class="devices-row-text">
                  <span class="related-primary">Entities not linked to a device</span>
                  <span class="related-secondary">Shown in the app, but not listed under any device above</span>
                </span>
              </button>
              <span class="badge warn devices-avail" data-avail-device="__orphans__" hidden></span>
              ${bulk}
            </div>
            <div class="devices-body" id="devices-body-orphans"${expanded ? "" : " hidden"}>${rows.join("")}</div>
          </div>
        </div>
      </section>`;
  }

  _renderRelatedVisibilityView() {
    const root = this._root();
    const box = root?.getElementById("related-root");
    if (!box) return;
    this._syncRelatedVisibilityChrome();
    this._syncNamesLocaleChips();
    if (this._isDevicesNameInputFocused()) {
      // Someone is typing a name: redraw once they leave the field.
      this._devicesRenderPending = true;
      return;
    }
    this._devicesRenderPending = false;
    if (this._relatedVisibilityLoading || (!this._relatedVisibilityCatalog && !this._error)) {
      box.innerHTML = '<p class="related-empty">Loading devices…</p>';
      return;
    }
    if (!this._relatedVisibilityCatalog || !this._relatedVisibilityReady) {
      // Without what the app shows today every switch would read off.
      box.innerHTML = '<p class="related-empty">The devices could not be loaded. Select Refresh to try again.</p>';
      return;
    }
    const active = root.activeElement;
    const focusKey =
      active && box.contains(active) ? String(active.getAttribute("data-focus-key") || "") : "";
    const catalog = Array.isArray(this._relatedVisibilityCatalog)
      ? this._relatedVisibilityCatalog
      : [];
    const esc = (v) => this._esc(v);
    const query = String(this._relatedVisibilityQuery || "").trim().toLowerCase();
    const filter = this._devicesFilter || "all";
    this._syncDevicesRoomFilter(catalog);
    const room = this._devicesRoom || "";
    const locale = this._namesLocale();
    const sort = this._devicesPreviewSort();
    const allowed = this._allowedEntityIdsForAvailability();
    const rooms = new Map();
    let shownDevices = 0;
    for (const group of catalog) {
      const deviceId = String(group?.device_id || "");
      const areaKey = String(group?.area_id || "") || "__none__";
      if (room && room !== areaKey) continue;
      const state = this._relatedDeviceSelectionState(group);
      const shown = this._devicesSwitchPending.has(deviceId)
        ? this._devicesSwitchPending.get(deviceId)
        : state !== "none";
      if (filter === "shown" && !shown) continue;
      if (filter === "hidden" && shown) continue;
      const entityIds = this._devicesEntityIdsOf(group);
      const customIds = entityIds.filter((id) => this._devicesHasCustomName(id, locale));
      if (filter === "custom" && !customIds.length) continue;
      const deviceName = String(group?.device_name || deviceId);
      const deviceMatch = !query || `${deviceName} ${deviceId}`.toLowerCase().includes(query);
      const matchIds =
        query && !deviceMatch
          ? entityIds.filter((id) => this._devicesEntityMatches(id, query))
          : null;
      if (matchIds && !matchIds.length) continue;
      if (!rooms.has(areaKey)) {
        rooms.set(areaKey, {
          title: areaKey === "__none__" ? "No room" : this._devicesAreaName(areaKey),
          rows: [],
        });
      }
      rooms.get(areaKey).rows.push(
        this._devicesDeviceMarkup(group, {
          shown,
          state,
          customIds,
          matchIds,
          filter,
          locale,
          sort,
          allowed,
        })
      );
      shownDevices += 1;
    }
    const roomKeys = [...rooms.keys()]
      .filter((k) => k !== "__none__")
      .sort((a, b) =>
        rooms.get(a).title.localeCompare(rooms.get(b).title, undefined, { sensitivity: "base" })
      );
    if (rooms.has("__none__")) roomKeys.push("__none__");
    const parts = roomKeys.map((key) => {
      const r = rooms.get(key);
      return `
        <section class="people-group devices-group">
          <h2>${esc(r.title)} <span class="count">${r.rows.length}</span></h2>
          <div class="people-list devices-list">${r.rows.join("")}</div>
        </section>`;
    });
    if (!room) {
      const ctx = { query, filter, locale, sort, allowed };
      parts.push(
        this._devicesManualGroupMarkup(ctx),
        this._devicesHelpersGroupMarkup(ctx),
        this._devicesOrphansGroupMarkup(ctx)
      );
    }
    const html = parts.filter(Boolean).join("");
    let lead = "";
    if (!shownDevices) {
      if (!catalog.length && !query && filter === "all" && !room) {
        lead = '<p class="related-empty">No devices in Home Assistant yet.</p>';
      } else if (!html) {
        lead = '<p class="related-empty">Nothing matches.</p>';
      }
    }
    box.innerHTML = lead + html;
    this._hydrateRelatedIconSlots(box);
    this._syncDevicesAvailability();
    if (focusKey) {
      box.querySelector(`[data-focus-key="${CSS.escape(focusKey)}"]`)?.focus({ preventScroll: true });
    }
  }

  /** What the app shows saves on every change, a moment later, so a burst
   * of ticks is one save. */
  _markRelatedVisibilityChanged() {
    this._relatedVisibilityDirty = true;
    this._relatedVisibilityChangeSeq += 1;
    this._scheduleRelatedVisibilitySave();
  }

  _scheduleRelatedVisibilitySave(delay = 600) {
    if (this._relatedSaveTimer != null) clearTimeout(this._relatedSaveTimer);
    this._relatedSaveTimer = setTimeout(() => {
      this._relatedSaveTimer = null;
      void this._saveRelatedVisibility();
    }, delay);
    this._syncRelatedVisibilityChrome();
  }

  async _awaitDashboardForDevices() {
    for (let i = 0; i < 150 && this._dashboardLoading; i += 1) {
      await new Promise((resolve) => setTimeout(resolve, 100));
    }
    if (!this._dashboard?.integration && !this._dashboardLoading) await this._loadDashboard();
  }

  async _saveRelatedVisibility() {
    if (this._relatedSaveTimer != null) {
      clearTimeout(this._relatedSaveTimer);
      this._relatedSaveTimer = null;
    }
    if (!this._hass || !this._relatedVisibilityDirty) return;
    // The save in flight starts the next one when it ends.
    if (this._relatedVisibilitySaving) return;
    if (!this._relatedVisibilityReady) {
      this._error =
        "Finest could not read what the app shows now, so changes here are not saved. Select Refresh.";
      this._noteDevicesSaved("visibility", false);
      return;
    }
    const seq = this._relatedVisibilityChangeSeq;
    this._relatedVisibilitySaving = true;
    this._syncRelatedVisibilityChrome();
    let ok = false;
    try {
      const allowlist = [...this._relatedVisibilitySelected]
        .map((id) => String(id || "").trim().toLowerCase())
        .filter(Boolean)
        .sort();
      const enabledDevices = [...this._relatedVisibilityEnabledDevices]
        .map((id) => String(id || "").trim())
        .filter(Boolean)
        .sort();
      for (const deviceId of enabledDevices) {
        this._ensureRelatedPrimaryForDevice(deviceId);
      }
      const primaryEntityByDeviceId = Object.fromEntries(
        [...this._relatedPrimaryEntityByDeviceId.entries()]
          .map(([deviceId, entityId]) => [
            String(deviceId || "").trim(),
            String(entityId || "").trim().toLowerCase(),
          ])
          .filter(
            ([deviceId, entityId]) =>
              enabledDevices.includes(deviceId) &&
              entityId &&
              this._relatedVisibilitySelected.has(entityId)
          )
          .sort(([a], [b]) => a.localeCompare(b))
      );
      const automationExcludes = [...this._relatedVisibilityAutomationExcludes]
        .map((id) => String(id || "").trim().toLowerCase())
        .filter((id) => id.startsWith("automation."))
        .sort();
      const helpersAllowlist = [...this._helperVisibilitySelected]
        .map((id) => String(id || "").trim().toLowerCase())
        .filter((id) => this._isHelperEntityId(id))
        .sort();
      const res = await this._call("finest_app/save_integration_admin_settings", {
        username: this._username(),
        related_entities_allowlist: allowlist,
        related_manual_entity_ids_text: String(this._relatedManualEntitiesText || ""),
        related_enabled_device_ids: enabledDevices,
        related_primary_entity_by_device_id: primaryEntityByDeviceId,
        related_automations_excludelist: automationExcludes,
        helpers_visible_allowlist: helpersAllowlist,
      });
      if (this._dashboard) {
        this._dashboard.integration = {
          ...(this._dashboard.integration || {}),
          ...(res?.integration || {}),
        };
      }
      // Related device/entity visibility drives dashboard template library sources.
      // Invalidate cached sources so Dashboard tab reflects latest selections.
      this._dashboardTemplateSources = null;
      if (seq === this._relatedVisibilityChangeSeq) {
        // Nothing changed while saving: take the integration's copy.
        this._relatedManualEntitiesTouched = false;
        this._syncRelatedManualEntitiesForm();
        this._relatedVisibilityDirty = false;
      }
      ok = true;
    } catch (e) {
      this._error = String(e?.message || e);
    } finally {
      this._relatedVisibilitySaving = false;
      this._noteDevicesSaved("visibility", ok);
      if (ok && this._relatedVisibilityDirty) this._scheduleRelatedVisibilitySave(0);
      if (ok) {
        this._refreshTranslationCatalogAfterVisibility();
        this._scheduleRelatedAvailabilityRefresh();
      }
    }
  }

  _bindDevicesPanel(root) {
    const panel = root.getElementById("related-panel");
    if (!panel) return;
    root.getElementById("refresh-related")?.addEventListener("click", async () => {
      // Send what is waiting first, so a refresh never drops a change.
      if (this._relatedVisibilityDirty) await this._saveRelatedVisibility();
      void this._loadRelatedVisibilityCatalog(true);
      void this._loadTranslationCatalog(true);
    });
    root.getElementById("related-search")?.addEventListener("input", (e) => {
      this._relatedVisibilityQuery = String(e?.target?.value || "").trim().toLowerCase();
      if (this._relatedSearchTimer != null) {
        clearTimeout(this._relatedSearchTimer);
      }
      this._relatedSearchTimer = setTimeout(() => {
        this._relatedSearchTimer = null;
        this._scheduleRelatedVisibilityRender(true);
      }, 200);
    });
    root.getElementById("related-room-filter")?.addEventListener("change", (e) => {
      this._devicesRoom = String(e?.target?.value || "");
      this._scheduleRelatedVisibilityRender(true);
    });
    root.getElementById("related-save-retry")?.addEventListener("click", () => {
      if (this._relatedVisibilityDirty) void this._saveRelatedVisibility();
      void this._flushTranslationSaves();
    });
    for (const btn of root.querySelectorAll("#translation-locale-picker button[data-locale]")) {
      btn.addEventListener("click", () => this._setNamesLocale(btn.getAttribute("data-locale")));
    }
    this._syncNamesLocaleChips();
    panel.addEventListener("click", (ev) => {
      if (this._mainTab !== "related") return;
      const target = ev.target;
      if (!(target instanceof Element)) return;
      const filterBtn = target.closest("button[data-related-filter]");
      if (filterBtn) {
        this._devicesFilter = String(filterBtn.getAttribute("data-related-filter") || "all");
        this._syncRelatedVisibilityChrome();
        this._scheduleRelatedVisibilityRender(true);
        return;
      }
      const toggleBtn = target.closest("button[data-related-toggle-device-id]");
      if (toggleBtn) {
        ev.preventDefault();
        const id = String(toggleBtn.getAttribute("data-related-toggle-device-id") || "").trim();
        if (id.startsWith("__")) this._toggleRelatedSectionDrawer(id);
        else if (id) void this._toggleRelatedDeviceDrawer(id);
        return;
      }
      const removeBtn = target.closest("button[data-related-remove-entity-id]");
      if (removeBtn) {
        ev.preventDefault();
        const entityId = String(removeBtn.getAttribute("data-related-remove-entity-id") || "").trim();
        if (entityId) this._removeAllowedEntityFromSettings(entityId);
        return;
      }
      if (target.closest("button[data-related-remove-all-missing]")) {
        ev.preventDefault();
        this._removeAllMissingAllowedEntities();
        return;
      }
      if (target.closest("#related-add-open")) {
        this._devicesAddOpen = true;
        this._devicesAddError = "";
        this._scheduleRelatedVisibilityRender(true);
        root.getElementById("related-add-input")?.focus();
        return;
      }
      if (target.closest("#related-add-cancel")) {
        this._devicesAddOpen = false;
        this._devicesAddError = "";
        this._devicesAddDraft = "";
        this._scheduleRelatedVisibilityRender(true);
        root.getElementById("related-add-open")?.focus();
        return;
      }
      if (target.closest("#related-add-submit")) {
        this._addManualEntityFromInput();
      }
    });
    panel.addEventListener("change", (ev) => {
      if (this._mainTab !== "related") return;
      const target = ev.target;
      if (!(target instanceof HTMLInputElement)) return;
      if (target.hasAttribute("data-name-entity-id")) {
        // Leaving a name field saves it now rather than after the pause.
        void this._flushTranslationSaves();
        return;
      }
      if (target.type === "radio") {
        const primaryDeviceId = String(
          target.getAttribute("data-related-primary-device-id") || ""
        ).trim();
        const primaryEntityId = String(
          target.getAttribute("data-related-primary-entity-id") || ""
        )
          .trim()
          .toLowerCase();
        if (primaryDeviceId && primaryEntityId && target.checked) {
          this._relatedPrimaryEntityByDeviceId.set(primaryDeviceId, primaryEntityId);
          this._markRelatedVisibilityChanged();
          this._scheduleRelatedVisibilityRender(true);
        }
        return;
      }
      if (target.type !== "checkbox") return;
      const helperEntityId = String(target.getAttribute("data-helper-entity-id") || "")
        .trim()
        .toLowerCase();
      if (helperEntityId) {
        this._onHelperEntityCheckboxChange(helperEntityId, target.checked);
        return;
      }
      const deviceId = String(target.getAttribute("data-related-device-id") || "").trim();
      const entityId = String(target.getAttribute("data-related-entity-id") || "")
        .trim()
        .toLowerCase();
      if (!deviceId) return;
      if (entityId) {
        void this._onRelatedEntityCheckboxChange(deviceId, entityId, target.checked);
        return;
      }
      void this._onRelatedDeviceCheckboxChange(deviceId, target.checked);
    });
    panel.addEventListener("input", (ev) => {
      const target = ev.target;
      if (!(target instanceof HTMLInputElement)) return;
      if (target.hasAttribute("data-name-entity-id")) this._onDevicesNameInput(target);
      else if (target.id === "related-add-input") this._devicesAddDraft = target.value;
    });
    panel.addEventListener("keydown", (ev) => {
      const target = ev.target;
      if (!(target instanceof HTMLInputElement) || target.id !== "related-add-input") return;
      if (ev.key === "Enter") {
        ev.preventDefault();
        this._addManualEntityFromInput();
      } else if (ev.key === "Escape") {
        ev.preventDefault();
        this._devicesAddOpen = false;
        this._devicesAddError = "";
        this._devicesAddDraft = "";
        this._scheduleRelatedVisibilityRender(true);
        root.getElementById("related-add-open")?.focus();
      }
    });
    root.getElementById("related-root")?.addEventListener("focusout", () => {
      if (!this._devicesRenderPending) return;
      requestAnimationFrame(() => {
        if (this._devicesRenderPending && !this._isDevicesNameInputFocused()) {
          this._renderRelatedVisibilityView();
        }
      });
    });
  }

  _personKind(row) {
    const role = String(row.role || "").trim().toLowerCase();
    const userType = String(row.user_type || role).trim().toLowerCase();
    if (role === "owner" || userType === "owner") return "owner";
    if (role === "co_owner" || userType === "co_owner") return "co_owner";
    if (userType === "resident") return "resident";
    if (userType === "guest") return "guest";
    return userType || role || "unknown";
  }

  _isInviteSlot(row) {
    const kind = this._personKind(row);
    return kind === "guest" || kind === "resident";
  }

  _fmtPeopleOnMap(row) {
    const labels = row.people_shown_on_map_labels || [];
    if (!labels.length) return "None";
    if (labels.some((p) => p.person_entity_id === "__all__")) return "Everyone";
    return labels
      .map((p) => p.friendly_name || p.person_entity_id)
      .filter(Boolean)
      .join(", ");
  }

  _fmtScopedList(items, limit = 6) {
    const list = (items || []).map((x) => String(x || "").trim()).filter(Boolean);
    if (!list.length) return "";
    if (list.length <= limit) return list.join(", ");
    const shown = list.slice(0, limit).join(", ");
    return `${shown} and ${list.length - limit} more`;
  }

  _fmtDeviceAccess(row) {
    const kind = this._personKind(row);
    if (kind === "owner" || kind === "co_owner") {
      return "All devices (owner)";
    }
    if (!this._isLimitedMember(row)) {
      return "All devices";
    }
    const parts = [];
    const domains = this._fmtScopedList(row.allowed_domains);
    const areas = this._fmtScopedList(row.allowed_area_labels || row.allowed_area_ids);
    const ids = Array.isArray(row.allowed_entity_ids) ? row.allowed_entity_ids : [];
    const labels = Array.isArray(row.allowed_entity_labels) ? row.allowed_entity_labels : ids;
    const doorLabels = [];
    const deviceLabels = [];
    ids.forEach((id, i) => {
      (this._isDoorEntityId(id) ? doorLabels : deviceLabels).push(labels[i] || id);
    });
    const doors = this._fmtScopedList(doorLabels);
    const entities = this._fmtScopedList(deviceLabels);
    if (domains) parts.push(`Kinds of device: ${domains}`);
    if (areas) parts.push(`Rooms: ${areas}`);
    if (doors) parts.push(`Doors: ${doors}`);
    if (entities) parts.push(`Single devices: ${entities}`);
    return parts.length ? parts.join(" · ") : "Nothing yet (no device chosen)";
  }

  /** A resident or guest without Everything. */
  _isLimitedMember(row) {
    const kind = this._personKind(row);
    if (kind === "owner" || kind === "co_owner") return false;
    return (row.permissions_mode || "all") === "scoped";
  }

  /** Who holds a limited member to their devices: Home Assistant, or only the app. */
  _fmtLimitsEnforcement(row) {
    if (row.ha_group === "admin") return "Only the app limits them (Home Assistant administrator)";
    if (row.ha_group === "finest") return "Home Assistant enforces it";
    if (row.ha_group === "read_only") {
      return "Read-only in Home Assistant until it accepts Finest's limits";
    }
    return "Only the app limits them for now";
  }

  _statusBadge(status) {
    const map = {
      active: ["Active", "status-active"],
      paused: ["Paused", "status-paused"],
      expired: ["Expired", "status-expired"],
      revoked: ["Access ended", "status-revoked"],
    };
    const [label, cls] = map[status] || [status, ""];
    return `<span class="badge ${cls}">${this._esc(label)}</span>`;
  }

  _pushQuotaBarClass(count, limit) {
    const pct = limit > 0 ? count / limit : 0;
    if (pct >= 1) return "danger";
    if (pct >= 0.8) return "warn";
    return "";
  }

  _fmtPushQuotaSummary(device) {
    if (!device?.has_push_token && !device?.push_daily_limit) return "";
    const limit = Number(device.push_daily_limit) || 500;
    const count = Number(device.push_today_count) || 0;
    const remaining = Number.isFinite(device.push_remaining_today)
      ? device.push_remaining_today
      : Math.max(0, limit - count);
    const date = device.push_today_date || "today";
    const exceeded = Boolean(device.push_quota_exceeded);
    const suffix = exceeded ? " · daily limit reached" : ` · ${remaining} left`;
    return `${count} of ${limit} today (${date}, UTC)${suffix}`;
  }

  _pushDeviceLabel(device) {
    const deviceName = String(device?.device_name || "").trim();
    const displayName = String(device?.push_display_name || "").trim();
    const deviceId = String(device?.device_id || "").trim();
    if (deviceName) return deviceName;
    if (displayName) return displayName;
    if (deviceId) {
      return deviceId.length > 16 ? `…${deviceId.slice(-12)}` : deviceId;
    }
    return "Device";
  }

  _pushQuotaHistoryChart(history, limit = 500) {
    const rows = Array.isArray(history) ? history : [];
    if (!rows.length) {
      return '<p class="empty">No notifications sent yet.</p>';
    }
    const maxCount = Math.max(limit, ...rows.map((h) => Number(h.count) || 0), 1);
    const cols = rows
      .map((row) => {
        const count = Number(row.count) || 0;
        const pct = Math.max(1, Math.round((count / maxCount) * 100));
        const day = String(row.date || "").slice(5);
        const title = `${row.date}: ${count}`;
        const cls = count > 0 ? "" : " zero";
        return `
          <div class="push-quota-chart-col" title="${this._esc(title)}">
            <div class="push-quota-chart-bar${cls}" style="height:${pct}%"></div>
            <div class="push-quota-chart-label">${this._esc(day)}</div>
          </div>`;
      })
      .join("");
    return `<div class="push-quota-chart" aria-label="Notifications per day, last 30 days">${cols}</div>`;
  }

  _pushQuotaDeviceBlock(device, { showUser = false } = {}) {
    const label = this._pushDeviceLabel(device);
    const limit = Number(device.push_daily_limit) || 500;
    const count = Number(device.push_today_count) || 0;
    const pct = limit > 0 ? Math.min(100, Math.round((count / limit) * 100)) : 0;
    const barCls = this._pushQuotaBarClass(count, limit);
    const plat = device.platform ? ` · ${device.platform}` : "";
    const user = showUser && device.username ? ` · ${device.username}` : "";
    return `
      <div class="push-quota-device">
        <div class="push-quota-head">
          <div>
            <strong>${this._esc(label)}</strong>
            <div class="push-quota-meta">${this._esc(plat)}${this._esc(user)}</div>
          </div>
          <div>${this._esc(this._fmtPushQuotaSummary(device))}</div>
        </div>
        <div class="push-quota-bar-wrap" aria-hidden="true">
          <div class="push-quota-bar ${barCls}" style="width:${pct}%"></div>
        </div>
        ${this._pushQuotaHistoryChart(device.push_history_30d, limit)}
      </div>`;
  }

  _renderPushAdminView() {
    const root = this._root();
    const host = root?.getElementById("push-admin-root");
    if (!host) return;
    if (!this._dashboard) {
      host.innerHTML = '<p class="empty">Loading notification use…</p>';
      return;
    }
    host.innerHTML =
      this._renderPushQuotaSection() + this._renderAutomationMuteSection();
  }

  _renderPushQuotaSection() {
    const devices = (this._dashboard?.push_notification_devices || []).filter(
      (d) => d && (d.push_display_name || d.device_name || d.device_id)
    );
    if (!devices.length) {
      return `
        <section class="push-quota-section">
          <h2>Daily notification limits</h2>
          <p class="empty">No phones are set up for notifications yet.</p>
        </section>`;
    }
    const blocks = devices
      .map((d) => this._pushQuotaDeviceBlock(d, { showUser: true }))
      .join("");
    return `
      <section class="push-quota-section">
        <h2>Daily notification limits</h2>
        <p class="hint">Each phone can receive 500 notifications a day. The count resets at midnight UTC. Silent updates that keep the app's access current, and notifications that fail to arrive, are not counted.</p>
        ${blocks}
      </section>`;
  }

  _renderAutomationMuteSection() {
    const report = this._dashboard?.automation_notification_mutes;
    if (!report) return "";
    const byAutomation = Array.isArray(report.by_automation)
      ? report.by_automation
      : [];
    if (!byAutomation.length) {
      return `
        <section class="mute-section">
          <h2>Muted automation notifications</h2>
          <p class="hint">When someone mutes an automation, only their own notifications stop.</p>
          <p class="empty">Nobody in the household has muted an automation.</p>
        </section>`;
    }

    const automationBlocks = byAutomation
      .map((row) => {
        const label = row.label || row.automation_entity_id || "Automation";
        const entityId = row.automation_entity_id
          ? `<div class="mute-block-sub">${this._esc(row.automation_entity_id)}</div>`
          : "";
        const mutedUsers = Array.isArray(row.users) ? row.users : [];
        const items = mutedUsers
          .map((user) => {
            const name = user.display_name || user.username || "Unknown user";
            const meta = user.username ? ` (${user.username})` : "";
            return `<li>${this._esc(name)}${this._esc(meta)}</li>`;
          })
          .join("");
        return `
          <div class="mute-block">
            <div class="mute-block-title">${this._esc(label)}</div>
            ${entityId}
            <ul class="mute-list">${items}</ul>
          </div>`;
      })
      .join("");

    const total = Number(report.total_mutes) || 0;
    return `
      <section class="mute-section">
        <h2>Muted automation notifications</h2>
        <p class="hint">When someone mutes an automation, only their own notifications stop. ${total} mute${total === 1 ? "" : "s"} in place.</p>
        ${automationBlocks}
      </section>`;
  }

  _bindCardActions(container) {
    if (!container || container._finestActionsBound) return;
    container._finestActionsBound = true;
    container.addEventListener("click", (e) => {
      const btn = e.target.closest("button[data-action]");
      if (!btn) return;
      btn.closest("details.more-menu")?.removeAttribute("open");
      const action = btn.getAttribute("data-action");
      const personId = btn.getAttribute("data-person-id");
      if (!personId) return;
      if (action === "remove-device") {
        const deviceId = btn.getAttribute("data-device-id");
        void this._removePersonDevice(personId, deviceId);
        return;
      }
      if (action === "edit") void this._openInviteModal("edit", personId);
      if (action === "regen-qr") void this._regenerateInviteQr(personId);
      if (action === "reset-passkeys") void this._resetPasskeyAccess(personId);
      if (action === "pause") this._pauseAccess(personId);
      if (action === "resume") this._resumeAccess(personId);
      if (action === "revoke") this._revokeAccess(personId);
      if (action === "restore") this._restoreAccess(personId);
      if (action === "extend") void this._openInviteModal("edit", personId, { extend: true });
      if (action === "clear-qr") this._clearInviteQr(personId);
      if (action === "delete-user") this._openDeleteSlotModal(personId);
    });
  }

  async _pauseAccess(personId) {
    if (!confirm("Pause this person's access? They will be signed out of the Finest app.")) return;
    await this._runPersonAction("finest_app/set_person_access_hold_state", {
      person_entity_id: personId,
      account_on_hold: true,
    });
  }

  async _resumeAccess(personId) {
    const row = (this._dashboard?.invitations || []).find(
      (r) => r.person_entity_id === personId
    );
    if (row?.revoked || row?.status === "revoked") {
      await this._restoreAccess(personId);
      return;
    }
    await this._runPersonAction("finest_app/set_person_access_hold_state", {
      person_entity_id: personId,
      account_on_hold: false,
    });
  }

  async _revokeAccess(personId) {
    if (
      !confirm(
        "End this person's access? Their Home Assistant login is turned off and they are signed out of the Finest app. This also signs them out of Home Assistant everywhere, including the Home Assistant app and any access tokens."
      )
    )
      return;
    await this._runPersonAction("finest_app/revoke_person_access", {
      person_entity_id: personId,
    });
  }

  async _restoreAccess(personId) {
    if (!confirm("Restore this person's access?")) return;
    await this._runPersonAction("finest_app/restore_person_access", {
      person_entity_id: personId,
    });
  }

  async _clearInviteQr(personId) {
    if (
      !confirm(
        "Clear this person's invite QR code? Their account and invite stay. Only the QR code and PIN for joining are removed, and unused codes stop working."
      )
    )
      return;
    await this._runPersonAction("finest_app/clear_invite_qr", {
      person_entity_id: personId,
    });
  }

  _openDeleteSlotModal(personId) {
    const root = this._root();
    const modal = root?.getElementById("delete-slot-modal");
    if (!modal) return;
    const row = (this._dashboard?.invitations || []).find(
      (r) => String(r.person_entity_id || "").trim() === String(personId || "").trim()
    );
    // ``username`` on an admin row is the storage key -- the row's own key, which
    // is what the server wants confirmed. It survives a missing person entity,
    // which a display name does not, and that is the case this button exists for.
    const slotKey = String(row?.username || "").trim();
    if (!slotKey) {
      this._error =
        "This person cannot be deleted from here because their Finest login name is missing.";
      this._syncMainUi();
      return;
    }
    const name = String(row?.display_name || row?.name || slotKey).trim();
    this._deleteSlotTarget = { slotKey, personId: String(personId || "").trim(), name };
    const sub = root.getElementById("delete-slot-modal-subtitle");
    if (sub) sub.textContent = `${name} · ${slotKey} · ${personId}`;
    const hint = root.getElementById("delete-slot-key-hint");
    if (hint) hint.textContent = slotKey;
    const field = root.getElementById("delete-slot-confirm");
    if (field) field.value = "";
    const action = root.getElementById("delete-slot-ha-action");
    if (action) action.value = "disable";
    const alsoPerson = root.getElementById("delete-slot-person");
    if (alsoPerson) alsoPerson.checked = false;
    this._syncDeleteSlotConfirmState();
    modal.hidden = false;
  }

  _closeDeleteSlotModal() {
    const modal = this._root()?.getElementById("delete-slot-modal");
    if (modal) modal.hidden = true;
    this._deleteSlotTarget = null;
  }

  _syncDeleteSlotConfirmState() {
    const root = this._root();
    const btn = root?.getElementById("confirm-delete-slot");
    if (!btn) return;
    const typed = String(
      root.getElementById("delete-slot-confirm")?.value || ""
    ).trim();
    const wanted = String(this._deleteSlotTarget?.slotKey || "").trim();
    // Mirrors the server's own confirm_slot_key check, so the button cannot send
    // a request that is going to be refused.
    btn.disabled = !wanted || typed.toLowerCase() !== wanted.toLowerCase();
  }

  async _deleteFinestSlotFromModal() {
    const root = this._root();
    const target = this._deleteSlotTarget;
    if (!target?.slotKey) return;
    const haAction = String(
      root?.getElementById("delete-slot-ha-action")?.value || "disable"
    );
    const alsoPerson = Boolean(
      root?.getElementById("delete-slot-person")?.checked
    );
    this._closeDeleteSlotModal();
    await this._runPersonAction("finest_app/purge_finest_user_slot", {
      slot_key: target.slotKey,
      confirm_slot_key: target.slotKey,
      person_entity_id: target.personId,
      ha_user_action: haAction,
      delete_person_entity: alsoPerson,
    });
  }

  async _runPersonAction(type, extra) {
    this._busy = true;
    this._syncMainUi();
    try {
      await this._call(type, {
        username: this._username(),
        ...extra,
      });
      this._error = "";
      await this._loadDashboard();
      await this._loadSlots();
    } catch (e) {
      this._error = String(e?.message || e);
      this._syncMainUi();
    } finally {
      this._busy = false;
      this._syncMainUi();
    }
  }

  _slotByPersonId(personId) {
    const wanted = String(personId || "").trim();
    return (
      (this._slots || []).find(
        (s) => String(s.person_entity_id || "").trim() === wanted
      ) || null
    );
  }

  async _removePersonDevice(personId, deviceId) {
    const did = String(deviceId || "").trim();
    if (!did) return;
    if (
      !confirm(
        "Sign this phone out? It can no longer sign in with its passkey. The shared dashboard is kept. This also removes the phone from Home Assistant's Mobile App integration, including its location history."
      )
    )
      return;
    await this._runPersonAction("finest_app/remove_person_device", {
      person_entity_id: personId,
      device_id: did,
    });
  }

  async _resetPasskeyAccess(personId) {
    if (
      !confirm(
        "Sign this person out of every phone? Their Finest sign-ins are removed, and they need a new code (Add a phone) to sign in again. Their other Home Assistant sessions (browser, Home Assistant app, access tokens) stay. This also removes their phones from Home Assistant's Mobile App integration, including their location history."
      )
    )
      return;
    await this._runPersonAction("finest_app/reset_passkey_access", {
      person_entity_id: personId,
    });
  }

  async _regenerateInviteQr(personId) {
    if (
      !confirm(
        "Add a device? The new QR code works once and expires in 15 minutes. Earlier unused codes stop working."
      )
    )
      return;
    this._busy = true;
    this._error = "";
    this._inviteResult = null;
    this._syncMainUi();
    try {
      if (!this._slots.length) await this._loadSlots();
      let slot = this._slotByPersonId(personId);
      if (!slot) {
        await this._loadSlots();
        slot = this._slotByPersonId(personId);
      }
      const username = this._username();
      if (slot) {
        // Only the code. Saving the access in this tab's copy first gave back
        // whatever had been taken away since the tab was opened.
        const res = await this._call("finest_app/generate_invite_qr", {
          username,
          person_entity_id: personId,
          regenerate: true,
        });
        this._inviteResult = res;
        this._inviteQrName = String(slot.display_name || "").trim();
      } else {
        // Legacy owner/co-owner without an invite slot: mint via owner QR path.
        const row =
          (this._dashboard?.owners || []).find(
            (r) => r.person_entity_id === personId
          ) ||
          (this._dashboard?.co_owners || []).find(
            (r) => r.person_entity_id === personId
          );
        const target = String(row?.username || "").trim();
        if (!target) {
          throw new Error(
            "This person has no invite yet. Invite them as a new user, or tick them under Owners on the Home tab."
          );
        }
        const res = await this._call("finest_app/generate_owner_qr", {
          username,
          target_username: target,
        });
        this._inviteResult = res;
        this._inviteQrName = this._personName(row);
      }
      await this._loadDashboard();
      await this._loadSlots();
    } catch (e) {
      this._error = String(e?.message || e);
      this._inviteResult = null;
    } finally {
      this._busy = false;
      this._syncMainUi();
      this._syncPeopleQrResult();
      this._syncInviteResults();
    }
  }

  async _openInviteModal(mode, personId = "", { extend = false } = {}) {
    if (mode !== "edit" && this._homeHasNoOwner()) {
      this._error = OWNER_REQUIRED_TEXT;
      this._syncError();
      return;
    }
    this._inviteModalMode = mode === "edit" ? "edit" : "invite";
    this._editPersonId = mode === "edit" ? String(personId || "").trim() : "";
    this._inviteResult = null;
    this._error = "";
    if (mode === "edit") {
      // Read now: an older copy would be saved over what changed since.
      await this._loadSlots();
      const slot = this._slotByPersonId(this._editPersonId);
      if (!slot) {
        this._error =
          this._error || "Could not read this person's access. Select Refresh and try again.";
        this._inviteModalMode = null;
        this._editPersonId = "";
        this._syncError();
        return;
      }
      this._editAccessRevision = String(slot.access_revision || "");
      this._editExpiresAt = Number(slot.expires_at) || 0;
      this._form.inviteNewEnd = Boolean(extend);
      this._applySlotToInviteForm(slot);
      this._form.inviteMode = "existing";
      this._form.inviteSlot = this._editPersonId;
    } else {
      this._form = {
        ...this._form,
        inviteMode: "new",
        inviteSlot: "",
        inviteDisplayName: "",
        inviteUsername: "",
        inviteKind: "guest",
        inviteLocalOnly: true,
        inviteShareAllResidents: false,
        inviteResidents: "",
        invitePermissionsAll: false,
        inviteDomains: "",
        inviteEntities: "",
        inviteAreas: "",
        inviteDoors: "",
        inviteIndefinite: true,
        inviteLifetimeUnit: "days",
        inviteLifetimeValue: "7",
        inviteShareLocation: false,
        inviteVoice: false,
      };
      this._editVoiceOriginal = null;
      this._restoreFormFields();
    }
    const modal = this._root()?.getElementById("invite-modal");
    if (modal) modal.hidden = false;
    void this._ensureInviteFormAux();
    this._syncInviteFormUi();
    this._syncInviteResults();
    this._syncPeopleQrResult();
  }

  _closeInviteModal() {
    const modal = this._root()?.getElementById("invite-modal");
    if (modal) modal.hidden = true;
    this._inviteModalMode = null;
    this._editPersonId = "";
    this._syncInviteResults();
    this._syncPeopleQrResult();
  }

  async _onInviteModalPrimary() {
    if (this._inviteModalMode === "edit") {
      await this._saveInviteAccessOnly();
      return;
    }
    await this._generateInvite();
  }

  async _saveInviteAccessOnly() {
    this._persistFormState();
    const personId = this._editPersonId || this._form.inviteSlot;
    if (!personId) {
      this._error = "Choose a person to edit.";
      this._syncMainUi();
      return;
    }
    this._busy = true;
    this._error = "";
    this._syncInviteFormUi();
    try {
      const access = this._buildInviteAccessPayload();
      // User type is immutable after invite creation (server: user_type_locked).
      delete access.invite_kind;
      const extend = this._form.inviteKind === "guest" && Boolean(this._form.inviteNewEnd);
      if (!extend) {
        delete access.is_indefinite_lifetime;
        delete access.lifetime_unit;
        delete access.lifetime_value;
      }
      access.extend_access = extend;
      if (this._editAccessRevision) access.access_revision = this._editAccessRevision;
      const upsertPayload = {
        username: this._username(),
        person_entity_id: personId,
        ...access,
        ...this._voicePermissionPayload(true),
      };
      const displayName = String(this._form.inviteDisplayName || "").trim();
      if (displayName) upsertPayload.display_name = displayName;
      await this._call("finest_app/upsert_person_access", upsertPayload);
      await this._loadDashboard();
      await this._loadSlots();
      this._closeInviteModal();
    } catch (e) {
      this._error = String(e?.message || e);
    } finally {
      this._busy = false;
      this._syncMainUi();
    }
  }

  _renderPeopleView() {
    const root = this._root();
    const host = root?.getElementById("people-root");
    if (!host) return;
    const chips = root.getElementById("people-status-chips");
    if (chips) {
      for (const btn of chips.querySelectorAll("button[data-status-filter]")) {
        btn.classList.toggle(
          "active",
          btn.getAttribute("data-status-filter") === this._peopleStatusFilter
        );
      }
    }
    if (!this._dashboard) {
      host.innerHTML = '<p class="field-hint">Loading people…</p>';
      return;
    }
    const owners = this._dashboard.owners || [];
    const coOwners = this._dashboard.co_owners || [];
    const invites = this._dashboard.invitations || [];
    const filter = this._peopleStatusFilter || "all";
    const matchStatus = (r) => filter === "all" || r.status === filter;
    const residents = invites.filter((r) => r.user_type === "resident" && matchStatus(r));
    const guests = invites.filter((r) => r.user_type !== "resident" && matchStatus(r));
    const runners = filter === "all" ? [...owners, ...coOwners] : [];
    if (!this._peopleOpen) this._peopleOpen = new Set();

    const group = (title, hint, rows, actionsFn) =>
      rows.length
        ? `<section class="people-group">
            <h2>${this._esc(title)} <span class="count">${rows.length}</span></h2>
            ${hint ? `<p class="field-hint">${this._esc(hint)}</p>` : ""}
            <div class="people-list">${rows.map((r) => this._personRow(r, actionsFn(r))).join("")}</div>
          </section>`
        : "";

    // Home Assistant refused Finest's per-person groups: limited members are
    // read-only until it is fixed (member_access fail-safe).
    const groupsProblem = this._dashboard.member_groups_problem;
    const warning = groupsProblem
      ? `<p class="field-hint warn" id="people-ha-groups-warning" role="alert">${this._esc(
          groupsProblem.message ||
            "Home Assistant didn't accept Finest's per-person limits, so limited members are read-only until this is fixed. Update Finest."
        )}</p>`
      : "";
    const html =
      warning +
      group("Runs the home", "", runners, (r) => this._ownerRoleActions(r)) +
      group("Residents", "Live here: the whole home, and the family map.", residents, (r) =>
        this._inviteActions(r)
      ) +
      group("Guests", "Only the devices and time you give them.", guests, (r) => this._inviteActions(r));
    host.innerHTML =
      html ||
      `<p class="field-hint">${
        filter === "all"
          ? "Nobody yet. Invite the people who live here, or a guest, with Invite someone."
          : "Nobody with this status."
      }</p>`;

    for (const el of host.querySelectorAll("details.person")) {
      el.addEventListener("toggle", () => {
        const id = el.getAttribute("data-person-id");
        if (el.open) this._peopleOpen.add(id);
        else this._peopleOpen.delete(id);
      });
    }
    this._bindCardActions(host);
  }

  _roleLabel(row) {
    const role = String(row.role || row.user_type || "");
    return (
      { owner: "Owner", co_owner: "Co-owner", resident: "Resident", guest: "Guest" }[role] ||
      (row.user_type === "resident" ? "Resident" : "Guest")
    );
  }

  _presenceLabel(state) {
    const s = String(state || "").trim();
    if (!s || s === "unknown" || s === "unavailable") return "";
    if (s === "home") return "At home";
    if (s === "not_home") return "Away";
    return s.charAt(0).toUpperCase() + s.slice(1).replace(/_/g, " ");
  }

  _relativeTime(ts) {
    const t = Number(ts);
    if (!Number.isFinite(t) || t <= 0) return "";
    const secs = Math.round((t > 1e12 ? t / 1000 : t) - Date.now() / 1000);
    const abs = Math.abs(secs);
    const fmt = (n, unit) => `${n} ${unit}${n === 1 ? "" : "s"}`;
    let span;
    if (abs < 90) span = "a moment";
    else if (abs < 5400) span = fmt(Math.round(abs / 60), "minute");
    else if (abs < 129600) span = fmt(Math.round(abs / 3600), "hour");
    else span = fmt(Math.round(abs / 86400), "day");
    return secs < 0 ? `${span} ago` : `in ${span}`;
  }

  _personRow(row, actions) {
    const esc = (s) => this._esc(s);
    const pid = String(row.person_entity_id || "");
    const name = this._personName(row) || pid;
    const devices = Array.isArray(row.devices) ? row.devices : [];
    const presence = this._presenceLabel(row.person_state);
    const sub = [
      this._roleLabel(row),
      devices.length ? `${devices.length} ${devices.length === 1 ? "phone" : "phones"}` : "No phone yet",
      presence,
    ].filter(Boolean);
    const tags = [];
    if (row.status && row.status !== "active") tags.push(this._statusBadge(row.status));
    if (row.local_access_only) tags.push(`<span class="badge warn">Home network only</span>`);
    if (this._isLimitedMember(row)) {
      tags.push(
        row.ha_group === "admin"
          ? `<span class="badge warn" title="${esc(this._fmtLimitsEnforcement(row))}">Limited in the app</span>`
          : `<span class="badge" title="${esc(this._fmtLimitsEnforcement(row))}">Limited</span>`
      );
    }
    if (this._isInviteSlot(row) && !row.is_indefinite_lifetime && row.expires_at && row.status === "active") {
      tags.push(`<span class="badge">Ends ${esc(this._relativeTime(row.expires_at))}</span>`);
    }
    if (row.qr?.configured && !row.qr?.is_expired && !row.qr?.is_exhausted) {
      tags.push(`<span class="badge status-active">Invite code waiting</span>`);
    }
    const initial = (name.match(/[A-Za-zÀ-žА-я0-9]/) || ["?"])[0].toUpperCase();

    const deviceRows = devices
      .map((d) => {
        const did = String(d.device_id || "").trim();
        const plat = { ios: "iPhone", android: "Android" }[String(d.platform || "").toLowerCase()] || d.platform || "";
        const bits = [
          plat,
          d.last_seen_at ? `seen ${this._relativeTime(d.last_seen_at)}` : "",
          d.logged_out ? "signed out" : d.has_push_token ? "" : "no notifications",
        ].filter(Boolean);
        return `<li><span><strong>${esc(this._pushDeviceLabel(d))}</strong>${
          bits.length ? ` <span class="muted">${esc(bits.join(" · "))}</span>` : ""
        }</span>${
          did
            ? `<button type="button" class="link-like danger-link" data-action="remove-device" data-person-id="${esc(pid)}" data-device-id="${esc(did)}">Sign out</button>`
            : ""
        }</li>`;
      })
      .join("");

    const facts = this._personFacts(row)
      .map(([k, v]) => `<div><dt>${esc(k)}</dt><dd>${esc(v)}</dd></div>`)
      .join("");

    return `
      <details class="person" data-person-id="${esc(pid)}" ${this._peopleOpen.has(pid) ? "open" : ""}>
        <summary>
          <span class="avatar" aria-hidden="true">${esc(initial)}</span>
          <span class="person-main">
            <span class="person-name">${esc(name)}</span>
            <span class="person-sub">${esc(sub.join(" · "))}</span>
          </span>
          <span class="person-tags">${tags.join("")}</span>
        </summary>
        <div class="person-body">
          <dl class="facts">${facts}</dl>
          <div class="person-devices">
            <h4>Phones</h4>
            ${deviceRows ? `<ul>${deviceRows}</ul>` : `<p class="field-hint">Not signed in on a phone yet. Add a phone shows a code to scan.</p>`}
          </div>
          ${actions}
        </div>
      </details>`;
  }

  _personFacts(row) {
    const kind = this._personKind(row);
    const invite = this._isInviteSlot(row);
    const out = [["Sign-in name", row.username || "—"]];
    out.push(["Can control", this._fmtDeviceAccess(row)]);
    if (this._isLimitedMember(row) && row.ha_group) {
      out.push(["Limits", this._fmtLimitsEnforcement(row)]);
    }
    if (row.ha_group === "finest" || (this._isLimitedMember(row) && row.ha_group_name)) {
      out.push(["Home Assistant group", row.ha_group_name || "—"]);
    }
    if (typeof row.voice_allowed === "boolean") out.push(["Voice", row.voice_allowed ? "Yes" : "No"]);
    if (kind === "guest") out.push(["Sees on the map", this._fmtPeopleOnMap(row)]);
    if (row.primary_location_device || row.primary_location_manual_required) {
      out.push([
        "Location from",
        row.primary_location_manual_required
          ? "Choose a phone in Home Assistant"
          : this._fmtEntity(row.primary_location_device),
      ]);
    }
    if (invite) {
      out.push(["Access ends", row.is_indefinite_lifetime ? "Never" : this._fmtTs(row.expires_at)]);
      if (row.qr?.configured) out.push(["Invite code", this._fmtInviteQrLine(row.qr || {})]);
      if (row.invited_by) out.push(["Invited by", row.invited_by]);
    }
    return out;
  }

  _actionBar(primary, more) {
    const esc = (s) => this._esc(s);
    const btn = ([action, label, pid, cls = ""]) =>
      `<button type="button" class="${cls}" data-action="${action}" data-person-id="${esc(pid)}">${esc(label)}</button>`;
    return `<div class="person-actions">
      ${primary.map(btn).join("")}
      ${
        more.length
          ? `<details class="more-menu"><summary>More</summary><div class="more-items">${more.map(btn).join("")}</div></details>`
          : ""
      }
    </div>`;
  }

  _inviteActions(row) {
    const pid = row.person_entity_id;
    const st = row.status;
    const primary = [];
    const more = [];
    if (st === "active" || st === "paused") primary.push(["regen-qr", "Add a phone", pid, "primary"]);
    if (st === "expired") primary.push(["extend", "Give access back", pid, "primary"]);
    if (st === "revoked") primary.push(["restore", "Give access back", pid, "primary"]);
    if (st !== "revoked") primary.push(["edit", "Change access", pid]);
    if (st === "active") more.push(["pause", "Pause access", pid]);
    if (st === "paused") primary.push(["resume", "Resume access", pid]);
    if (st === "active" || st === "paused") more.push(["revoke", "End access", pid, "danger"]);
    more.push(["reset-passkeys", "Sign out of every phone", pid, "danger"]);
    if (row.qr?.configured) more.push(["clear-qr", "Cancel the invite code", pid, "danger"]);
    // Offered for every status, including rows whose person entity or login is
    // already gone -- those are exactly the ones nothing else could remove, and
    // they still hold passkeys, which is all the login ceremony reads.
    more.push(["delete-user", "Delete…", pid, "danger"]);
    return this._actionBar(primary, more);
  }

  _ownerRoleActions(row) {
    const pid = row.person_entity_id;
    if (!pid) return "";
    const more = [["reset-passkeys", "Sign out of every phone", pid, "danger"]];
    if (row.qr?.configured) more.push(["clear-qr", "Cancel the invite code", pid, "danger"]);
    return this._actionBar([["regen-qr", "Add a phone", pid, "primary"]], more);
  }

  _restoreFormFields() {
    const root = this._root();
    if (!root) return;
    const f = this._form;
    const set = (id, val) => {
      const el = root.getElementById(id);
      if (el) el.value = val;
    };
    const setCheck = (id, on) => {
      const el = root.getElementById(id);
      if (el) el.checked = Boolean(on);
    };
    set("invite-display-name", f.inviteDisplayName);
    set("invite-username", f.inviteUsername);
    set("invite-kind", f.inviteKind || "guest");
    setCheck("invite-local-only", f.inviteLocalOnly);
    setCheck("invite-share-all-residents", f.inviteShareAllResidents);
    setCheck("invite-permissions-all", f.invitePermissionsAll);
    set("invite-domains", f.inviteDomains);
    set("invite-entities", f.inviteEntities);
    setCheck("invite-indefinite", f.inviteIndefinite);
    setCheck("invite-new-end", f.inviteNewEnd);
    set("invite-lifetime-unit", f.inviteLifetimeUnit || "days");
    set("invite-lifetime-value", f.inviteLifetimeValue || "7");
    setCheck("invite-share-location", f.inviteShareLocation);
    setCheck("invite-voice", f.inviteVoice);
    this._fillResidentPicker();
    this._fillAreaPicker();
    this._fillDoorPicker();
  }

  async _loadSlots() {
    if (!this._hass) return;
    this._slotsLoading = true;
    this._syncInviteFormUi();
    try {
      const username = this._username();
      const res = await this._call("finest_app/list_people_access", {
        username,
      });
      this._slots = res?.guest_slots || [];
      this._slotsDirty = true;
      if (!this._error) this._error = "";
    } catch (e) {
      this._slots = [];
      this._error = String(e?.message || e);
    } finally {
      this._slotsLoading = false;
      this._syncInviteFormUi();
      this._syncError();
    }
  }

  _formatWsError(err) {
    if (!err) return "Something went wrong.";
    const message = String(err?.message || "").trim();
    if (message) return message;
    const code = String(err?.code || "").trim();
    return code || String(err);
  }

  async _generateInvite() {
    this._persistFormState();
    const f = this._form;

    if (!String(f.inviteDisplayName || "").trim()) {
      this._error = "Enter a display name for the new person.";
      this._syncMainUi();
      this._syncInviteResults();
      return;
    }

    // Fixed invite QR policy: single use, 15-minute validity (server-enforced).

    this._busy = true;
    this._error = "";
    this._inviteResult = null;
    this._syncInviteFormUi();
    this._syncInviteResults();
    try {
      const access = this._buildInviteAccessPayload();
      const username = this._username();
      const createPayload = {
        username,
        display_name: String(f.inviteDisplayName || "").trim(),
        ...access,
        ...this._voicePermissionPayload(false),
      };
      const inviteUser = String(f.inviteUsername || "").trim();
      if (inviteUser) createPayload.invite_username = inviteUser;
      // Inviting someone who already has a Home Assistant login here is the
      // ordinary case -- the installer's own account, one left behind by a
      // failed delete -- and the answer wanted is "use that one". Without this
      // the invite dead-ends on username_in_use with nothing to do about it.
      createPayload.link_existing_ha_user = true;
      // Linking never renames that login unless the owner ticked it.
      createPayload.rename_linked_ha_user = Boolean(
        this._root()?.getElementById("invite-rename-linked")?.checked
      );
      const created = await this._call(
        "finest_app/create_or_prepare_guest_invite",
        createPayload
      );
      const slot = created?.guest_slot;
      const personId = String(slot?.person_entity_id || "").trim();
      if (!personId.startsWith("person.")) {
        throw new Error("The invite was created but could not be shown. Refresh and find the person in the list.");
      }
      this._form.inviteSlot = personId;
      this._editPersonId = personId;

      const res = await this._call("finest_app/generate_invite_qr", {
        username,
        person_entity_id: personId,
      });
      this._inviteResult = res;
      this._inviteQrName = String(f.inviteDisplayName || "").trim();
      await this._loadDashboard();
      await this._loadSlots();
    } catch (e) {
      this._error = String(e?.message || e);
      this._inviteResult = null;
    }
    this._busy = false;
    // Made: the form is done, and the code opens in its own popup.
    if (this._inviteResult?.qr_png_base64) this._closeInviteModal();
    this._syncMainUi();
    this._syncInviteResults();
    this._syncPeopleQrResult();
  }

  async _copyText(text) {
    const value = String(text || "").trim();
    if (!value) return false;
    try {
      if (navigator.clipboard?.writeText) {
        await navigator.clipboard.writeText(value);
        return true;
      }
    } catch (_) {
      /* HA panels often run in iframes that block clipboard-write. */
    }
    const ta = document.createElement("textarea");
    ta.value = value;
    ta.setAttribute("readonly", "");
    ta.style.cssText = "position:fixed;left:-9999px;top:0;opacity:0;";
    document.body.appendChild(ta);
    ta.focus();
    ta.select();
    ta.setSelectionRange(0, value.length);
    let ok = false;
    try {
      ok = document.execCommand("copy");
    } catch (_) {
      ok = false;
    }
    ta.remove();
    return ok;
  }

  _bindCopyButton(btn, text, idleLabel) {
    if (!btn) return;
    const label = idleLabel || btn.textContent || "Copy";
    btn.addEventListener("click", async () => {
      const ok = await this._copyText(text);
      if (!ok) return;
      btn.textContent = "Copied";
      btn.disabled = true;
      window.setTimeout(() => {
        btn.textContent = label;
        btn.disabled = false;
      }, 1400);
    });
  }

  _fmtInviteUses(maxUses) {
    const n = Number(maxUses);
    if (!Number.isFinite(n) || n <= 0) return "—";
    return n === 1 ? "1 use" : `${n} uses`;
  }

  _inviteQrFingerprint(result) {
    if (!result || typeof result !== "object") return "";
    return [
      result.qr_png_base64 || "",
      result.qr_pin || "",
      result.qr_text || "",
      result.qr_max_uses ?? "",
      result.qr_expires_at ?? "",
      result.message || "",
      result.home_wifi_only ? "wifi" : "",
    ].join("\0");
  }

  _renderInviteQrInto(box, { copyPinId, copyLinkId }) {
    if (!box) return;
    const fp = this._inviteQrFingerprint(this._inviteResult);
    if (
      box.dataset.inviteQrFp === fp &&
      (fp === "" ? box.childNodes.length === 0 : box.childNodes.length > 0)
    ) {
      return;
    }
    if (this._inviteResult?.message && !this._inviteResult?.qr_png_base64) {
      box.innerHTML = `<p class="hint">${this._esc(this._inviteResult.message)}</p>`;
      box.dataset.inviteQrFp = fp;
      return;
    }
    if (!this._inviteResult?.qr_png_base64) {
      box.innerHTML = "";
      box.dataset.inviteQrFp = "";
      return;
    }
    const pin = String(this._inviteResult.qr_pin || "").trim();
    const deepLink = String(this._inviteResult.qr_text || "").trim();
    const uses = this._fmtInviteUses(this._inviteResult.qr_max_uses);
    const expires = this._fmtTs(this._inviteResult.qr_expires_at);
    const pinBlock = pin
      ? `<div class="invite-qr-field">
          <span class="invite-field-label">PIN</span>
          <div class="input-with-action">
            <input type="text" readonly value="${this._esc(pin)}" aria-label="Invite PIN" />
            <button type="button" id="${copyPinId}">Copy PIN</button>
          </div>
        </div>`
      : "";
    const linkBlock = deepLink
      ? `<div class="invite-qr-field invite-link-field">
          <span class="invite-field-label">Invite link</span>
          <div class="input-with-action">
            <input type="text" readonly value="${this._esc(deepLink)}" aria-label="Invite link" />
            <button type="button" id="${copyLinkId}">Copy link</button>
          </div>
        </div>`
      : "";
    const wifiOnly = this._inviteResult.home_wifi_only
      ? `<p class="hint invite-qr-wifi-only">This code works on the home Wi-Fi only, because Home Assistant has no address on the internet.</p>`
      : "";
    box.innerHTML = `
      <img alt="Invite QR code" src="data:image/png;base64,${this._inviteResult.qr_png_base64}" />
      ${wifiOnly}
      <div class="invite-qr-fields">
        ${pinBlock}
        ${linkBlock}
      </div>
      <dl class="kv invite-qr-meta">
        <dt>Uses</dt><dd>${this._esc(uses)}</dd>
        <dt>Expires</dt><dd>${this._esc(expires)}</dd>
      </dl>
    `;
    box.dataset.inviteQrFp = fp;
    if (pin) {
      this._bindCopyButton(box.querySelector(`#${copyPinId}`), pin, "Copy PIN");
    }
    if (deepLink) {
      this._bindCopyButton(
        box.querySelector(`#${copyLinkId}`),
        deepLink,
        "Copy link"
      );
    }
  }

  _syncInviteResults() {
    const root = this._root();
    const box = root?.getElementById("invite-results");
    if (!box) return;
    if (!this._inviteModalMode) {
      if (box.childNodes.length || box.dataset.inviteQrFp) {
        box.innerHTML = "";
        box.dataset.inviteQrFp = "";
      }
      return;
    }
    this._renderInviteQrInto(box, {
      copyPinId: "copy-pin",
      copyLinkId: "copy-invite-link",
    });
  }

  /** The invite QR popup: after an invite is made, or Add a device on a
   * person. The invite form shows its own result while it is open. */
  _syncPeopleQrResult() {
    const root = this._root();
    const modal = root?.getElementById("invite-qr-modal");
    const box = root?.getElementById("people-qr-result");
    if (!box || !modal) return;
    if (this._inviteModalMode || !this._inviteResult?.qr_png_base64) {
      modal.hidden = true;
      if (box.childNodes.length || box.dataset.inviteQrFp) {
        box.innerHTML = "";
        box.dataset.inviteQrFp = "";
      }
      return;
    }
    const subtitle = root.getElementById("invite-qr-subtitle");
    if (subtitle) {
      subtitle.textContent = this._inviteQrName
        ? `For ${this._inviteQrName}. It works once and expires in 15 minutes.`
        : "It works once and expires in 15 minutes.";
    }
    const opening = modal.hidden;
    modal.hidden = false;
    this._renderInviteQrInto(box, {
      copyPinId: "copy-people-pin",
      copyLinkId: "copy-people-invite-link",
    });
    if (opening) root.getElementById("close-invite-qr")?.focus();
  }

  _closeInviteQr() {
    this._inviteResult = null;
    this._inviteQrName = "";
    this._syncPeopleQrResult();
  }


  // --- Voice assistant (global switch + backend choice) -----------------
  //
  // Same shape as the WebRTC tab: _load fetches, _syncVoiceForm writes
  // into the DOM, _syncVoiceChrome owns busy/disabled state, _save posts back.
  // The _voiceTouched guard is load-bearing -- HA pushes a fresh
  // hass object every few seconds, and without it the form-sync would revert a
  // half-made choice.

  _voiceReasonText(reason) {
    switch (reason) {
      case "":
        return "Ready.";
      case "not_configured":
        return "No API key saved yet.";
      case "addon_not_installed":
        return "The add-on is not installed.";
      case "addon_not_running":
        return "The add-on is installed but not running.";
      case "addon_unavailable":
        return "This Home Assistant cannot find the add-on.";
      case "ingress_unavailable":
        return "The add-on is running but cannot be reached. Try restarting it.";
      case "pipeline_unavailable":
        return "Home Assistant has no voice assistant set up yet.";
      case "pipeline_not_allowed":
        return "No voice assistant is ticked below, so voice cannot run.";
      case "stt_unavailable":
        return "The Home Assistant voice assistant has no speech-to-text set up.";
      case "tts_unavailable":
        return "Finest speech is off or unreachable, so replies are shown but not spoken.";
      case "unknown_provider":
        return "This version of Finest does not include that assistant.";
      default:
        return "Not available.";
    }
  }

  async _loadVoiceSettings(force = false) {
    if (!this._hass || this._voiceLoading) return;
    if (!force && this._voiceSettings) return;
    this._voiceLoading = true;
    this._syncVoiceChrome();
    try {
      const res = await this._call("finest_app/get_voice_settings", {
        username: this._username(),
      });
      this._voiceSettings = res || null;
      this._error = "";
      if (!this._voiceTouched) this._syncVoiceForm();
    } catch (e) {
      this._error = String(e?.message || e);
    } finally {
      this._voiceLoading = false;
      this._syncVoiceChrome();
      this._syncError();
    }
  }

  _syncVoiceForm() {
    const root = this._root();
    if (!root || !this._voiceSettings) return;
    const settings = this._voiceSettings;

    const enabled = root.getElementById("voice-enabled");
    if (enabled) enabled.checked = Boolean(settings.voice_enabled);

    const select = root.getElementById("voice-provider");
    if (select) select.value = "assist_pipeline";

    const pipelineList = root.getElementById("voice-pipelines");
    if (pipelineList) {
      const pipelines = Array.isArray(settings.pipelines) ? settings.pipelines : [];
      pipelineList.innerHTML = pipelines
        .map((pipeline) => {
          const id = this._escapeHtml(pipeline.id);
          // The language is what makes two similarly named pipelines tellable
          // apart, and picking the wrong one is how Serbian speech ends up in
          // an English transcriber.
          const language = pipeline.language
            ? ` · ${this._escapeHtml(pipeline.language)}`
            : "";
          const noStt = pipeline.stt_engine ? "" : " (no speech-to-text)";
          return (
            `<div class="checkbox-row">` +
            `<input type="checkbox" data-pipeline-id="${id}" id="voice-pipeline-${id}"` +
            `${pipeline.allowed ? " checked" : ""} />` +
            `<label for="voice-pipeline-${id}">` +
            `${this._escapeHtml(pipeline.name || pipeline.id)}${language}${noStt}` +
            `</label></div>`
          );
        })
        .join("");
      const empty = root.getElementById("voice-pipelines-empty");
      if (empty) empty.hidden = pipelines.length > 0;
    }

    const status = root.getElementById("voice-provider-status");
    if (status) {
      const assist = (Array.isArray(settings.providers) ? settings.providers : []).find(
        (provider) => provider.id === "assist_pipeline"
      );
      if (!settings.voice_enabled) {
        status.textContent = "Off: the app shows no microphone.";
      } else if (assist && !assist.available) {
        status.textContent = `On, but it cannot run yet: ${this._voiceReasonText(assist.reason)}`;
      } else {
        status.textContent = "On: everyone allowed to use voice sees the microphone.";
      }
    }
    this._syncFinestVoice();
  }

  _syncFinestVoice() {
    const root = this._root();
    const box = root?.getElementById("finest-voice-status");
    if (!box) return;
    const fv = this._voiceSettings?.finest_voice || {};
    const picker = root.getElementById("finest-voice-picker");
    // An upcoming service: a home without it sees nothing about it here.
    const section = root.getElementById("finest-voice-section");
    if (section) section.hidden = !fv.available;
    if (fv.available) {
      box.innerHTML = `<p class="status-line"><span class="badge on">Included</span> A natural voice for this home, hosted by Finest.</p>
        <p class="field-hint">Home Assistant uses it where you choose it: under Settings › Voice assistants, pick “Finest” as the text-to-speech of an assistant. Automations can speak with it too.</p>`;
      const sel = root.getElementById("finest-voice-select");
      const voices = Array.isArray(fv.voices) ? fv.voices : [];
      if (sel && !this._voiceTouched) {
        const opts = [`<option value="">Finest's default</option>`].concat(
          voices.map(
            (v) =>
              `<option value="${this._escapeHtml(v.id)}">${this._escapeHtml(v.name)}${
                v.language ? ` (${this._escapeHtml(v.language)})` : ""
              }</option>`
          )
        );
        sel.innerHTML = opts.join("");
        sel.value = String(fv.tts_voice || "");
      }
      if (picker) picker.hidden = voices.length === 0;
    } else {
      box.innerHTML = "";
      if (picker) picker.hidden = true;
    }
  }

  _syncVoiceChrome() {
    const root = this._root();
    if (!root) return;
    const busy = Boolean(this._voiceLoading || this._voiceSaving);
    const busyEl = root.getElementById("voice-busy");
    if (busyEl) busyEl.hidden = !this._voiceSaving;
    for (const id of ["voice-enabled", "voice-provider", "voice-save"]) {
      const el = root.getElementById(id);
      if (el) el.disabled = busy;
    }

    const fvSelect = root.getElementById("finest-voice-select");
    if (fvSelect) fvSelect.disabled = busy;
    for (const box of this._voicePipelineBoxes()) box.disabled = busy;
  }

  // Every rendered pipeline checkbox, in the order the panel drew them.
  _voicePipelineBoxes() {
    const root = this._root();
    if (!root) return [];
    return Array.from(
      root.getElementById("voice-pipelines")?.querySelectorAll("[data-pipeline-id]") || []
    );
  }

  // The ticked pipeline ids, or null to leave the stored allowlist alone.
  //
  // Null unless someone actually touched a box. Saving the form is not the same
  // as writing an allowlist: a home that never configured one renders as
  // all-ticked, and persisting that would silently convert "every pipeline,
  // including ones added later" into "exactly these three" -- for an integrator
  // who opened this tab to change the backend and never looked at the list.
  //
  // Once touched the ticks are sent literally, empty included. Unticking every
  // box means the app gets no pipeline and voice does not run, which is the
  // whole point of an allowlist that is honoured.
  _voicePipelineSelection() {
    if (!this._voicePipelinesTouched) return null;
    return this._voicePipelineBoxes()
      .filter((box) => box.checked)
      .map((box) => String(box.dataset.pipelineId || ""));
  }

  async _saveVoiceSettings() {
    if (!this._hass || this._voiceSaving) return;
    const root = this._root();
    if (!root) return;

    this._voiceSaving = true;
    this._syncVoiceChrome();
    const pipelines = this._voicePipelineSelection();
    try {
      const res = await this._call("finest_app/save_voice_settings", {
        username: this._username(),
        voice_enabled: Boolean(root.getElementById("voice-enabled")?.checked),
        voice_provider: "assist_pipeline",
        ...(pipelines === null ? {} : { voice_pipelines: pipelines }),
        ...(this._voiceSettings?.finest_voice?.available
          ? { tts_voice: String(root.getElementById("finest-voice-select")?.value || "") }
          : {}),
      });
      this._voiceSettings = res || null;
      this._voiceTouched = false;
      this._voicePipelinesTouched = false;
      this._syncVoiceForm();
      this._error = "";
    } catch (e) {
      this._error = String(e?.message || e);
    } finally {
      this._voiceSaving = false;
      this._syncVoiceChrome();
      this._syncError();
    }
  }
  };

  customElements.define("finest-panel", FinestPanel);
})();

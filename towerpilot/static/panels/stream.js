// Emulator Stream card: the MJPEG img, its error line and the docked "Current Run" cells. Port of the legacy render()
// stream block; the section element stays shell-owned and this panel renders its two children.
import { render } from "preact";
import { useRef } from "preact/hooks";
import { html, fmtDuration } from "../ui.js";
import { status, streamReload, openWiki } from "../store.js";

export const enabled = true;

function liveRate(battle) {
  // [text, title] of the Live Coins/hr cell; no title until the first status has arrived (legacy markup has none)
  if (!battle) return ["—", undefined];
  if (battle.live_coins_per_hour_fmt) {
    return [`${battle.live_coins_per_hour_fmt}/hr`, battle.coins_raw ? `Balance: ${battle.coins_raw}` : "Live in-run rate"];
  }
  if (battle.coins_raw) {
    return [`${battle.coins_raw}`, `Balance: ${battle.coins_raw} (sampling live Coins/hr…)`];
  }
  return ["—", "Samples live HUD coin rate during battle"];
}

function Stream() {
  const data = status.value;
  const stamp = streamReload.value;
  // Legacy only ever sets the aspect ratio from a valid frame size and only ever hides (never clears) the error text.
  const ratio = useRef(undefined);
  const errorText = useRef("");

  const stream = (data && data.stream) || {};
  const battle = data ? data.battle || {} : null;

  if (Array.isArray(stream.frame_size) && stream.frame_size.length === 2) {
    const [w, h] = stream.frame_size;
    if (w > 0 && h > 0) ratio.current = `aspect-ratio: ${w} / ${h}`;
  }
  if (stream.error) errorText.current = String(stream.error);

  const tier = battle && battle.tier !== null && battle.tier !== undefined ? String(battle.tier) : null;
  const wave = battle && battle.wave !== null && battle.wave !== undefined ? String(battle.wave) : "—";
  const elapsed = battle && battle.elapsed_sec !== null && battle.elapsed_sec !== undefined
    ? fmtDuration(battle.elapsed_sec)
    : "—";
  const [rate, rateTitle] = liveRate(battle);
  const src = stamp > 0 ? "/api/stream.mjpg?t=" + stamp : "/api/stream.mjpg";

  return html`
    <div id="streamStage" class="stream-stage" style=${ratio.current}>
      <img id="streamImg" src=${src} alt="Emulator live stream" />
      <div id="streamError" class="stream-error" hidden=${!stream.error}>${errorText.current}</div>
    </div>
    <div class="run-telemetry docked-telemetry" aria-label="Current Run">
      <div class="stat-cell">
        <span class="stat-label">Tier</span>
        <button id="liveTierBtn" class="stat-value stat-link" type="button" disabled=${tier === null} data-tier=${tier === null ? undefined : tier} onClick=${() => {
          if (tier !== null) openWiki(`tier:${tier}`);
        }}>${tier === null ? "—" : `T${tier}`}</button>
      </div>
      <div class="stat-cell">
        <span class="stat-label">Wave</span>
        <span id="liveWave" class="stat-value">${wave}</span>
      </div>
      <div class="stat-cell">
        <span class="stat-label">Elapsed</span>
        <span id="liveElapsed" class="stat-value">${elapsed}</span>
      </div>
      <div class="stat-cell">
        <span class="stat-label">Live Coins/hr</span>
        <span id="liveCoinsPerHour" class="stat-value" title=${rateTitle}>${rate}</span>
      </div>
    </div>
  `;
}

export function mount(el) {
  render(html`<${Stream} />`, el);
}

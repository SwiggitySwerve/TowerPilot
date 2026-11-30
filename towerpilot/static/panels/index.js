import * as header from "./header.js";
import * as alerts from "./alerts.js";
import * as stream from "./stream.js";
import * as master from "./master.js";
import * as routines from "./routines.js";
import * as profiles from "./profiles.js";
import * as profile_drawer from "./profile_drawer.js";
import * as flow from "./flow.js";
import * as history from "./history.js";
import * as loadout from "./loadout.js";
import * as telemetry from "./telemetry.js";
import * as wiki from "./wiki.js";

// Ordered list of the twelve dashboard panels; app.js mounts the enabled ones into [data-panel=name].
export const panels = [
  { name: "header", module: header },
  { name: "alerts", module: alerts },
  { name: "stream", module: stream },
  { name: "master", module: master },
  { name: "routines", module: routines },
  { name: "profiles", module: profiles },
  { name: "profile_drawer", module: profile_drawer },
  { name: "flow", module: flow },
  { name: "history", module: history },
  { name: "loadout", module: loadout },
  { name: "telemetry", module: telemetry },
  { name: "wiki", module: wiki },
];

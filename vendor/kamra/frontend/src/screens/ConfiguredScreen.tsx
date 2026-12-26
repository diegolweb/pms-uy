import { ResourceScreen } from "../components/ResourceScreen"
import * as configs from "./configs"

export type ConfigName = keyof typeof configs

/** A ResourceScreen picked by config name, so the generic list screens and
 *  their configs load with the first route that needs them, not the shell. */
export default function ConfiguredScreen({ config }: { config: ConfigName }) {
  // keyed: going from one list to another starts the new one afresh, never with
  // the search and filters of the one before (Reservations opens on a status)
  return <ResourceScreen key={config} config={configs[config]} />
}

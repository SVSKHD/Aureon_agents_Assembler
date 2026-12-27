import type { BuiltinDef, Built } from './types'
import { BUILTINS as INFO } from './list'
import { anatomy } from './anatomy'
import * as water from './water'

const BUILD: Record<string, () => Built> = { anatomy, softener: water.softener, resin: water.resin, salt: water.salt, ro: water.ro, shower: water.shower, pipe: water.pipe, beforeafter: water.beforeafter, booster: water.booster, filter: water.filter, room: water.room }
export const BUILTINS: BuiltinDef[] = INFO.map((i) => ({ ...i, build: BUILD[i.id]! }))
export const builtinDef = (id: string | undefined) => BUILTINS.find((b) => b.id === id)

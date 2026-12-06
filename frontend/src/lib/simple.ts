// Simple mode: a flat panel of common filter rows over the same expression tree.
// The tree stays the only source of truth; this module converts between it and the rows.
import type { Condition, FieldDef, Group, Place } from './types'

/**
 * match: exact values ("is any of"), or patterns ("matches pattern") when a value has a wildcard.
 * contains: parts of a name. choice: enum values. flag: yes / no / either.
 * range: from/to, as at least (or above) / at most (or below) / between.
 */
export type SimpleKind = 'match' | 'contains' | 'choice' | 'flag' | 'range'

/** where: relation to one of your places (airport, range, …). what: the aircraft itself. */
export type SimpleSection = 'where' | 'what'

export interface SimpleField {
  field: string
  kind: SimpleKind
  section: SimpleSection
}

// Labels, units, help, enums, autocomplete and place support come from the field catalog.
// The place rows come first: what's at or headed to an airport or range is the point of the app.
export const SIMPLE_FIELDS: readonly SimpleField[] = [
  { field: 'predicted_arrival', kind: 'flag', section: 'where' },
  { field: 'predicted_entry', kind: 'flag', section: 'where' },
  { field: 'distance_nm', kind: 'range', section: 'where' },
  { field: 'height_above_place_ft', kind: 'range', section: 'where' },
  { field: 'registration', kind: 'match', section: 'what' },
  { field: 'callsign', kind: 'match', section: 'what' },
  { field: 'type_code', kind: 'match', section: 'what' },
  { field: 'airline_code', kind: 'match', section: 'what' },
  { field: 'operator', kind: 'contains', section: 'what' },
  { field: 'category', kind: 'choice', section: 'what' },
  { field: 'military', kind: 'flag', section: 'what' },
  { field: 'altitude_ft', kind: 'range', section: 'what' },
  { field: 'ground_speed_kt', kind: 'range', section: 'what' },
  { field: 'route_origin', kind: 'match', section: 'what' },
  { field: 'route_destination', kind: 'match', section: 'what' },
]

const KIND: Record<string, SimpleKind> = Object.fromEntries(SIMPLE_FIELDS.map((s) => [s.field, s.kind]))
const SECTION: Record<string, SimpleSection> = Object.fromEntries(SIMPLE_FIELDS.map((s) => [s.field, s.section]))

export function sectionOf(field: string): SimpleSection | null {
  return SECTION[field] ?? null
}

/**
 * Predicted rows with an optional "within N min": an extra `eta ≤ N·60 s` condition on the same
 * place, next to the predicted one, so the predicted field's confidence gate still applies.
 */
export const WITHIN_FIELD: Readonly<Record<string, string>> = {
  predicted_arrival: 'arrival_eta_s',
  predicted_entry: 'entry_eta_s',
}
const WITHIN_OF: Record<string, string> = Object.fromEntries(Object.entries(WITHIN_FIELD).map(([k, v]) => [v, k]))

export interface SimpleRow {
  field: string
  kind: SimpleKind
  /** Id of the condition this row writes, kept so funnel counts and explanations line up. */
  id: string
  values: string[]
  flag: boolean | null
  min: number | null
  max: number | null
  /** One-sided ranges may be strict (above/below) so existing trees round-trip; `between` is inclusive. */
  minStrict: boolean
  maxStrict: boolean
  place: number | null
  /** "Within N min" on predicted rows, in seconds (the ETA field's unit); written only with "yes". */
  withinS: number | null
  /** Id of the ETA condition "within" writes ('' for rows without one). */
  withinId: string
}

export type SimpleForm = SimpleRow[]

export interface SimpleOptions {
  /** Default place for a row whose field needs one (null for fields without places). */
  placeFor?: (field: string) => number | null
  fieldLabel?: (field: string) => string
  opLabel?: (field: string, op: string) => string
}

/** Pseudo places in a condition's place (the engine's ANY_VIEWPOINT, ANY_AIRPORT, ANY_AREA). */
export const ANY_VIEWPOINT = 0
/** The filter matches if one active airport satisfies it; the engine reports which one. */
export const ANY_AIRPORT = -1
export const ANY_AREA = -2

export const ANY_PLACE_LABELS: Record<number, string> = {
  [ANY_VIEWPOINT]: 'Any active viewpoint',
  [ANY_AIRPORT]: 'Any active airport',
  [ANY_AREA]: 'Any active area',
}

export function isAnyPlace(id: number | null | undefined): boolean {
  return id === ANY_VIEWPOINT || id === ANY_AIRPORT || id === ANY_AREA
}

type FieldPlaces = Pick<FieldDef, 'place' | 'place_roles' | 'any_viewpoint'>
type PlaceLite = Pick<Place, 'id' | 'role' | 'enabled' | 'is_home'>

function takesRole(fd: FieldPlaces, role: Place['role']): boolean {
  return fd.place && (!fd.place_roles.length || fd.place_roles.includes(role))
}

/** Whether a field can use a pseudo place at all (the engine's check). */
export function fieldTakesAnyPlace(fd: FieldPlaces, id: number): boolean {
  if (id === ANY_VIEWPOINT) return fd.place && fd.any_viewpoint
  if (id === ANY_AIRPORT) return takesRole(fd, 'airport')
  if (id === ANY_AREA) return takesRole(fd, 'area')
  return false
}

/**
 * The pseudo places a field's place picker offers: any active airport / area when you have a
 * place of that role (or `current` already uses it), and any active viewpoint where it works.
 */
export function anyPlaceOptions(
  fd: FieldPlaces,
  places: readonly Pick<Place, 'role'>[],
  current: number | null = null,
): { id: number; label: string }[] {
  const has = (role: Place['role']) => places.some((p) => p.role === role)
  const ids = [ANY_AIRPORT, ANY_AREA, ANY_VIEWPOINT].filter(
    (id) =>
      fieldTakesAnyPlace(fd, id) &&
      (id === ANY_VIEWPOINT || id === current || has(id === ANY_AIRPORT ? 'airport' : 'area')),
  )
  return ids.map((id) => ({ id, label: ANY_PLACE_LABELS[id] }))
}

/**
 * Default place for a new place row: "any active airport" when you have an enabled airport and
 * the field accepts airports, else "any active area" likewise, since those are what simple mode
 * is for. Without either, viewpoint fields fall back to "any active viewpoint", then home, then
 * whatever place the field accepts.
 */
export function defaultPlace(fd: FieldPlaces, places: readonly PlaceLite[]): number | null {
  if (!fd.place) return null
  const enabledRole = (role: Place['role']) => places.some((p) => p.enabled && p.role === role)
  if (takesRole(fd, 'airport') && enabledRole('airport')) return ANY_AIRPORT
  if (takesRole(fd, 'area') && enabledRole('area')) return ANY_AREA
  const fits = places.filter((p) => takesRole(fd, p.role))
  const enabled = fits.filter((p) => p.enabled)
  if (fd.any_viewpoint) return ANY_VIEWPOINT
  return (enabled.find((p) => p.is_home) ?? enabled[0] ?? fits[0])?.id ?? null
}

/**
 * Display place for a new filter (where notification distances and the ETA are measured from):
 * the airport, else the area, it matched, when you have one enabled; otherwise home.
 */
export function defaultDisplayPlace(places: readonly PlaceLite[]): number | null {
  if (places.some((p) => p.enabled && p.role === 'airport')) return ANY_AIRPORT
  if (places.some((p) => p.enabled && p.role === 'area')) return ANY_AREA
  return places.find((p) => p.is_home)?.id ?? null
}

/**
 * After a place is picked on one row, the empty place rows that accept it switch to it too,
 * so "arriving at KSLN" and "within 5 nm of" don't each need the place chosen again.
 * Filled rows keep their place; empty rows aren't in the tree, so the tree doesn't change.
 */
export function followPlace(
  form: SimpleForm,
  from: SimpleRow,
  accepts: (field: string, place: number) => boolean,
): void {
  const place = from.place
  if (place === null) return
  for (const r of form) {
    if (r !== from && rowIsEmpty(r) && accepts(r.field, place)) r.place = place
  }
}

const WILDCARD = /[*?[]/

export function hasWildcard(v: string): boolean {
  return WILDCARD.test(v)
}

function blankRow(spec: SimpleField, opts: SimpleOptions): SimpleRow {
  return {
    field: spec.field,
    kind: spec.kind,
    // One row per field, so a fixed id is unique in the tree and keeps round trips exact.
    id: `s-${spec.field}`,
    values: [],
    flag: null,
    min: null,
    max: null,
    minStrict: false,
    maxStrict: false,
    place: opts.placeFor?.(spec.field) ?? null,
    withinS: null,
    withinId: WITHIN_FIELD[spec.field] ? `s-${WITHIN_FIELD[spec.field]}` : '',
  }
}

export function emptyForm(opts: SimpleOptions = {}): SimpleForm {
  return SIMPLE_FIELDS.map((s) => blankRow(s, opts))
}

export function rowIsEmpty(row: SimpleRow): boolean {
  switch (row.kind) {
    case 'flag':
      return row.flag === null
    case 'range':
      return row.min === null && row.max === null
    default:
      return row.values.length === 0
  }
}

/** Sets one end of a range row. A two-sided range is `between` (inclusive), so it drops strictness. */
export function setRangeEnd(row: SimpleRow, end: 'min' | 'max', value: number | null): void {
  row[end] = value !== null && Number.isFinite(value) ? value : null
  if (row.min !== null && row.max !== null) {
    row.minStrict = false
    row.maxStrict = false
  }
}

/** A filled row that still compiles but probably doesn't mean what it says. */
export function rowWarning(row: SimpleRow): string | null {
  if (row.kind === 'range' && row.min !== null && row.max !== null && row.min > row.max) {
    return 'The first number is above the second, so this matches outside the range (wrap-around).'
  }
  return null
}

function rowToCondition(row: SimpleRow): Condition {
  const base = { type: 'cond' as const, id: row.id, field: row.field, place: row.place, enabled: true }
  switch (row.kind) {
    case 'match':
      return { ...base, op: row.values.some(hasWildcard) ? 'glob' : 'in', value: [...row.values] }
    case 'contains':
      return { ...base, op: 'contains', value: [...row.values] }
    case 'choice':
      return { ...base, op: 'in', value: [...row.values] }
    case 'flag':
      return { ...base, op: row.flag ? 'is_true' : 'is_false', value: null }
    case 'range':
      if (row.min !== null && row.max !== null) return { ...base, op: 'between', value: [row.min, row.max] }
      if (row.min !== null) return { ...base, op: row.minStrict ? 'gt' : 'ge', value: row.min }
      return { ...base, op: row.maxStrict ? 'lt' : 'le', value: row.max }
  }
}

/** The ETA condition a predicted row's "within N min" writes, if it has one. */
function withinCondition(row: SimpleRow): Condition | null {
  const field = WITHIN_FIELD[row.field]
  if (!field || row.kind !== 'flag' || row.flag !== true || row.withinS === null) return null
  return { type: 'cond', id: row.withinId, field, op: 'le', value: row.withinS, place: row.place, enabled: true }
}

/** Sets a predicted row's "within N min" from minutes (null, negative or not a number = no limit). */
export function setWithin(row: SimpleRow, minutes: number | null): void {
  row.withinS = minutes !== null && Number.isFinite(minutes) && minutes >= 0 ? Math.round(minutes * 60) : null
}

/**
 * Rows → the root group's children ("all of"). Empty rows are omitted. Conditions that were
 * already in `root` keep their order, so switching views never reshuffles a filter; a new
 * "within" condition goes right after its predicted one.
 */
export function toTree(form: SimpleForm, root: Group): Group {
  const before = new Map(root.children.map((c, i) => [c.id, i]))
  const ranked: { c: Condition; r: number }[] = []
  form
    .filter((r) => !rowIsEmpty(r))
    .forEach((row, i) => {
      const c = rowToCondition(row)
      const r = before.get(c.id) ?? root.children.length + i
      ranked.push({ c, r })
      const w = withinCondition(row)
      if (w) ranked.push({ c: w, r: before.get(w.id) ?? r + 0.5 })
    })
  const ordered = ranked.sort((a, b) => a.r - b.r).map((x) => x.c)
  return { ...root, mode: 'all', children: ordered }
}

export type SimpleResult = { ok: true; form: SimpleForm } | { ok: false; reasons: string[] }

function isStringList(v: unknown): v is string[] {
  return Array.isArray(v) && v.every((x) => typeof x === 'string')
}

function isNum(v: unknown): v is number {
  return typeof v === 'number' && Number.isFinite(v)
}

/**
 * The tree → rows, if it has the simple shape: an enabled "all of" root holding only enabled
 * conditions on simple-mode fields, one per field, with the operators those rows write.
 * Otherwise the reasons it doesn't fit, so the full builder can say why.
 */
export function fromTree(root: Group, opts: SimpleOptions = {}): SimpleResult {
  const label = (f: string) => (opts.fieldLabel ? opts.fieldLabel(f) : f)
  const opName = (f: string, op: string) => (opts.opLabel ? opts.opLabel(f, op) : op)
  const reasons: string[] = []
  if (!root.enabled) reasons.push('The conditions are switched off.')
  if (root.mode === 'any') reasons.push('It matches when any one condition is true; simple mode needs all of them.')
  if (root.mode === 'none') reasons.push('It matches when none of the conditions are true.')

  const form = emptyForm(opts)
  const byField = new Map(form.map((r) => [r.field, r]))
  const seen = new Set<string>()
  // "Within N min" conditions are read after their predicted rows, wherever they sit.
  const withins: Condition[] = []

  for (const child of root.children) {
    if (child.type === 'group') {
      reasons.push(`It has a nested group (${child.mode} of …).`)
      continue
    }
    const c = child
    if (!c.field) {
      reasons.push('A condition has no field chosen yet.')
      continue
    }
    if (WITHIN_OF[c.field]) {
      withins.push(c)
      continue
    }
    const row = byField.get(c.field)
    if (!row) {
      reasons.push(`'${label(c.field)}' isn't one of the simple-mode fields.`)
      continue
    }
    if (seen.has(c.field)) {
      reasons.push(`'${label(c.field)}' is used in more than one condition.`)
      continue
    }
    seen.add(c.field)
    if (!c.enabled) {
      reasons.push(`'${label(c.field)}' is switched off.`)
      continue
    }
    const why = fillRow(row, c)
    if (why) reasons.push(why.replace('{op}', `“${opName(c.field, c.op)}”`).replace('{field}', `'${label(c.field)}'`))
  }

  for (const c of withins) {
    const row = byField.get(WITHIN_OF[c.field])!
    const pred = `'${label(row.field)}: yes'`
    if (seen.has(c.field)) {
      reasons.push(`'${label(c.field)}' is used in more than one condition.`)
      continue
    }
    seen.add(c.field)
    if (!c.enabled) reasons.push(`'${label(c.field)}' is switched off.`)
    else if (c.op !== 'le') reasons.push(`'${label(c.field)}' uses “${opName(c.field, c.op)}”.`)
    else if (!isNum(c.value)) reasons.push(`'${label(c.field)}' needs a number.`)
    else if (!seen.has(row.field) || row.flag !== true || row.place !== c.place) {
      reasons.push(`'${label(c.field)}' is only simple as “within” next to ${pred} for the same place.`)
    } else {
      row.withinS = c.value
      row.withinId = c.id
    }
  }
  return reasons.length ? { ok: false, reasons } : { ok: true, form }
}

/** Copies one condition into its row; returns a reason template if it doesn't fit. */
function fillRow(row: SimpleRow, c: Condition): string | null {
  const unsupported = '{field} uses {op}.'
  row.id = c.id
  row.place = c.place
  const v = c.value
  switch (KIND[c.field]) {
    case 'match':
      if (c.op !== 'in' && c.op !== 'glob') return unsupported
      if (!isStringList(v)) return '{field} has an unexpected value.'
      if (c.op === 'in' && v.some(hasWildcard)) return '{field} has a value with * ? or [ matched literally.'
      if (c.op === 'glob' && v.length && !v.some(hasWildcard)) return '{field} uses a pattern without wildcards.'
      row.values = [...v]
      return null
    case 'contains':
    case 'choice':
      if (c.op !== (KIND[c.field] === 'contains' ? 'contains' : 'in')) return unsupported
      if (!isStringList(v)) return '{field} has an unexpected value.'
      row.values = [...v]
      return null
    case 'flag':
      if (c.op !== 'is_true' && c.op !== 'is_false') return unsupported
      row.flag = c.op === 'is_true'
      return null
    case 'range':
      if (c.op === 'between') {
        if (!Array.isArray(v) || v.length !== 2 || !isNum(v[0]) || !isNum(v[1])) return '{field} needs two numbers.'
        row.min = v[0]
        row.max = v[1]
        return null
      }
      if (!['ge', 'gt', 'le', 'lt'].includes(c.op)) return unsupported
      if (!isNum(v)) return '{field} needs a number.'
      if (c.op === 'ge' || c.op === 'gt') {
        row.min = v
        row.minStrict = c.op === 'gt'
      } else {
        row.max = v
        row.maxStrict = c.op === 'lt'
      }
      return null
  }
  return unsupported
}

// Last builder view chosen on this device. Browser storage can be missing or blocked.
const PREF_KEY = 'filter-builder-view'
export type BuilderView = 'simple' | 'advanced'

export function loadViewPref(): BuilderView | null {
  try {
    const v = localStorage.getItem(PREF_KEY)
    return v === 'simple' || v === 'advanced' ? v : null
  } catch {
    return null
  }
}

export function saveViewPref(v: BuilderView): void {
  try {
    localStorage.setItem(PREF_KEY, v)
  } catch {
    // Not remembered; the default applies next time.
  }
}

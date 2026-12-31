export const uid = (p = 'id') => `${p}_${Math.random().toString(36).slice(2, 10)}`
/** A new id for a part of a layer. Chance in effects goes by what stands before the first “_”, so the part keeps it and looks the same. */
export const partId = (of: string) => uid(/^[^_]{1,80}/.exec(of)?.[0] ?? 'clip')

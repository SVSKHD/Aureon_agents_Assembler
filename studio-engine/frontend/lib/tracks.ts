import { TRACKS, type Track, type TrackType } from './types'
const LABEL: Record<TrackType, string> = { video: 'Video', image: 'Image', text: 'Text', subtitle: 'Subtitles', voiceover: 'Voiceover', music: 'Music', sfx: 'Sound FX', logo: 'Logo', overlay: 'Overlay', animation: 'Animation', transition: 'Transitions', shape: 'Shapes', adjustment: 'Adjustment', mask: 'Mask', model3d: '3D media' }
export const trackLabel = (t: TrackType) => LABEL[t]
export const makeTrack = (type: TrackType, id: string = type, name = LABEL[type]): Track => ({ id, type, name, locked: false, hidden: false, muted: false, solo: false, volume: 1 })
/** Rarer track types are added from the timeline when needed. */
export const defaultTracks = (): Track[] => TRACKS.filter((t) => !['transition', 'shape', 'adjustment', 'mask', 'model3d'].includes(t)).map((t) => makeTrack(t))

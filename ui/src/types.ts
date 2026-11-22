export type Band = "accept" | "review" | "reject";

export interface SpotifyTrack {
  id: string;
  name: string;
  artists: string[];
  album: string;
  durationMs: number;
  isrc: string;
  url: string;
  display: string;
}

export interface Candidate {
  contentId: string;
  display: string;
  fileName: string;
  folderPath: string;
  lengthSeconds: number;
  bitRate: number;
  bpm: number;
  key: string;
  score: number;
  reason: string;
  titleScore: number;
  artistScore: number;
  durationScore: number;
  comment: string;
}

/** Audio features from ReccoBeats; 0..1 except tempo, key and loudness. */
export interface TrackFeatures {
  energy: number;
  energyLevel: number;
  danceLevel?: number;
  moodLevel?: number;
  /** Camelot key, e.g. "8A". Missing on features cached by older versions. */
  camelot?: string;
  danceability: number | null;
  valence: number | null;
  tempo: number | null;
  key: number | null;
  mode: number | null;
  loudness: number | null;
  acousticness: number | null;
  instrumentalness: number | null;
  speechiness: number | null;
  liveness: number | null;
}

export interface TrackPlan {
  track: SpotifyTrack;
  band: Band;
  contentId: string | null;
  score: number;
  reason: string;
  candidates: Candidate[];
}

export interface Coverage {
  matched: number;
  review: number;
  missing: number;
  total: number;
  percent: number;
}

export interface Playlist {
  id: string;
  name: string;
  trackCount: number;
  owner: string;
  snapshotId: string;
  selected?: boolean;
}

export interface PlaylistPlan {
  playlist: Playlist;
  tracks: TrackPlan[];
  toAdd: string[];
  toRemove: string[];
  coverage: Coverage;
  /** Set when Spotify refused to share the playlist's contents. */
  error: string | null;
}

export interface SyncPlan {
  playlists: PlaylistPlan[];
  coverage: Coverage;
}

export interface Status {
  db_path: string | null;
  rekordbox_running: boolean;
  tracks_indexed: number;
  authenticated: boolean;
  client_id_set: boolean;
  client_id_is_bundled: boolean;
  selected_playlists: string[];
  log_path?: string;
}

export interface Settings {
  clientId: string;
  autoAccept: number;
  reject: number;
  allowRemovals: boolean;
  onlySyncable: boolean;
  tagFeaturesOnSync: boolean;
  downloaderEnabled: boolean;
  downloadFolder: string;
  downloaderClientId: string;
  hasDownloaderSecret: boolean;
  spotdlPath: string;
}

export type DownloadState =
  | "queued"
  | "downloading"
  | "converting"
  | "done"
  | "failed"
  | "cancelled"
  | "skipped";

export interface DownloadJob {
  jobId: string;
  spotifyId: string;
  /** Track title, for jobs whose playlist is not on screen. */
  name: string;
  state: DownloadState;
  message: string;
  path: string;
}

export interface DownloadRecord {
  status: "done" | "failed";
  path: string;
  playlistName: string;
  error: string;
  exists: boolean;
}

export interface DownloaderStatus {
  enabled: boolean;
  spotdl: { path: string | null; source: string };
  ffmpeg: string | null;
  version: string;
  paused: boolean;
  reason: string;
  jobs: DownloadJob[];
}

export interface ApplyResult {
  playlistId: string;
  playlistName: string;
  added: number;
  removed: number;
  backupPath: string;
  matched: number;
  review: number;
  missing: number;
  total: number;
  /** Tracks whose Energy/Dance/Mood My Tags were written. */
  tagged?: number;
}

export interface Decision {
  spotify_id: string;
  content_id: string;
  accepted: boolean;
}

export interface HistoryEntry {
  playlistId: string;
  playlistName: string;
  added: number;
  removed: number;
  matched: number;
  total: number;
  coveragePercent: number;
  syncedAt: string;
  backupPath: string;
}

export interface StoredPlanInfo {
  snapshotId: string;
  createdAt: string;
  fingerprintMatches: boolean;
}

export interface CachedPlans {
  playlists: PlaylistPlan[];
  coverage: Coverage;
  stored: Record<string, StoredPlanInfo>;
}

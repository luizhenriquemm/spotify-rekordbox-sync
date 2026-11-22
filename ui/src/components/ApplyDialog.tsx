import { Spinner } from "./Spinner";
import type { ApplyResult } from "../types";

export interface ApplyState {
  phase: "running" | "done" | "error";
  message: string;
  results: ApplyResult[];
  error: string | null;
}

interface Props {
  state: ApplyState;
  onClose: () => void;
  onReveal: (path: string) => void;
  /** The core's log file, offered when the sync fails. */
  logPath?: string;
}

/**
 * What happens when you press Apply.
 *
 * Writing to rekordbox is the one irreversible step, so it gets its own
 * foreground dialog rather than a line in the status bar: it reports progress
 * while it runs, and afterwards states exactly what was written and where the
 * backup went, so the result is never something you have to go looking for.
 */
export function ApplyDialog({ state, onClose, onReveal, logPath }: Props) {
  const added = state.results.reduce((sum, entry) => sum + entry.added, 0);
  const removed = state.results.reduce((sum, entry) => sum + entry.removed, 0);
  // Shown separately: without it "in rekordbox" plus "missing" falls short of
  // the total, and tracks awaiting review look like they vanished.
  const reviewTotal = state.results.reduce((sum, entry) => sum + (entry.review ?? 0), 0);
  const backup = state.results[0]?.backupPath ?? "";
  const tagged = state.results.reduce((sum, entry) => sum + (entry.tagged ?? 0), 0);

  return (
    <div className="modal-backdrop">
      <div className="modal" onClick={(event) => event.stopPropagation()}>
        {state.phase === "running" && (
          <>
            <h2>Writing to rekordbox</h2>
            <div className="apply-running">
              <Spinner size={18} />
              <p className="hint">{state.message || "Working…"}</p>
            </div>
            <p className="hint">
              Your library is backed up first, and everything is written in a single
              transaction. Leave rekordbox closed until this finishes.
            </p>
          </>
        )}

        {state.phase === "done" && (
          <>
            <h2>Done</h2>
            <div className="health">
              <div className="health-row">
                <span>Tracks added</span>
                <span className="num">{added}</span>
              </div>
              {removed > 0 && (
                <div className="health-row">
                  <span>Tracks removed</span>
                  <span className="num">{removed}</span>
                </div>
              )}
              <div className="health-row">
                <span>Playlists written</span>
                <span className="num">{state.results.length}</span>
              </div>
              {tagged > 0 && (
                <div className="health-row" title="Energy, Dance and Mood My Tags, in the Vibe column">
                  <span>Tracks tagged with energy, dance and mood</span>
                  <span className="num">{tagged}</span>
                </div>
              )}
              {added === 0 && state.results.length > 0 && (
                <p className="hint">
                  Nothing new to add — rekordbox already had every matched track from
                  these playlists.
                </p>
              )}
            </div>

            {state.results.length > 0 && (
              <div className="table-wrap history">
                <table>
                  <thead>
                    <tr>
                      <th>playlist</th>
                      <th className="num">added</th>
                      <th className="num">removed</th>
                      <th className="num">in rekordbox</th>
                      <th className="num" title="Possible matches waiting for you to accept or reject. Not written.">
                        review
                      </th>
                      <th className="num">missing</th>
                    </tr>
                  </thead>
                  <tbody>
                    {state.results.map((entry) => (
                      <tr key={entry.playlistId}>
                        <td title={entry.playlistName}>{entry.playlistName}</td>
                        <td className="num">{entry.added || "—"}</td>
                        <td className="num">{entry.removed || "—"}</td>
                        <td className="num">
                          <span className="count ok">{entry.matched}</span>
                          <span className="count total"> / {entry.total}</span>
                        </td>
                        <td className="num">
                          {entry.review ? (
                            <span className="count review" title="possible matches you have not accepted yet — not added">
                              {entry.review}
                            </span>
                          ) : (
                            "—"
                          )}
                        </td>
                        <td className="num">
                          {entry.missing ? (
                            <span className="count bad" title="tracks you do not own — on the wantlist">
                              {entry.missing}
                            </span>
                          ) : (
                            "—"
                          )}
                        </td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            )}

            {reviewTotal > 0 && (
              <p className="hint warn">
                {reviewTotal} track{reviewTotal === 1 ? " is" : "s are"} waiting for review and{" "}
                {reviewTotal === 1 ? "was" : "were"} not added. Accept or reject{" "}
                {reviewTotal === 1 ? "it" : "them"} under <strong>review</strong>, then import again.
              </p>
            )}

            <p className="hint">
              Open rekordbox and look in the <code>Spotify</code> folder.
              {backup && (
                <>
                  {" "}
                  A backup of your library was saved first.
                </>
              )}
            </p>

            <div className="modal-actions">
              {backup && (
                <button className="ghost" onClick={() => onReveal(backup)}>
                  Show backup
                </button>
              )}
              <button className="primary" onClick={onClose}>
                Close
              </button>
            </div>
          </>
        )}

        {state.phase === "error" && (
          <>
            <h2>The sync did not finish</h2>
            <p className="hint warn">{state.error}</p>
            <p className="hint">
              An Apply is all-or-nothing: when it fails while writing, everything it wrote
              is rolled back and rekordbox stays as it was. Open <strong>In rekordbox</strong>{" "}
              to be sure, and <strong>Backups</strong> if you want to go back. The log has
              the details.
            </p>
            <div className="modal-actions">
              {logPath && (
                <button className="ghost" onClick={() => onReveal(logPath)}>
                  Show log
                </button>
              )}
              <button className="primary" onClick={onClose}>
                Close
              </button>
            </div>
          </>
        )}
      </div>
    </div>
  );
}

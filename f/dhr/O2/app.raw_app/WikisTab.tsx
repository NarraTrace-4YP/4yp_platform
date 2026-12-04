import React, { useEffect, useState } from 'react'
import { backend } from './wmill'
import {
  Build,
  CALL_STEPS,
  GUIDANCES,
  ModelCalls,
  STATUS_TEXT,
  errorMessage,
  formatDateTime,
  formatNumber,
  typeColour,
} from './shared'

type Props = { builds: Build[] | null; build: Build | null; onChoose: (id: string) => void }

export default function WikisTab({ builds, build, onChoose }: Props) {
  if (builds === null) return <div className="page muted">Loading…</div>
  if (!builds.length)
    return (
      <div className="page">
        <h2>No wikis yet</h2>
        <p>
          Run <code>f/dhr/O2/pipeline</code> in Windmill to build the first one. The Overview lists
          what to set up first.
        </p>
      </div>
    )
  return (
    <div className="page">
      <section>
        <h2>Every build</h2>
        <div className="table-wrap">
          <table className="table">
            <thead>
              <tr>
                <th>Wiki</th>
                <th>Status</th>
                <th>Reviews</th>
                <th className="num">Pages</th>
                <th className="num">Links</th>
                <th className="num">Model calls</th>
                <th>Made</th>
              </tr>
            </thead>
            <tbody>
              {builds.map((b) => (
                <tr
                  key={b.instance_id}
                  className={b.instance_id === build?.instance_id ? 'selected' : ''}
                  onClick={() => onChoose(b.instance_id)}
                >
                  <td>
                    <button className="link-button" onClick={() => onChoose(b.instance_id)}>
                      {b.name}
                    </button>
                    <div className="muted small mono">{b.instance_id}</div>
                  </td>
                  <td>
                    <span className={`status status-${b.status}`}>{STATUS_TEXT[b.status]}</span>
                    {b.progress && (b.status === 'building' || b.status === 'uploading') && (
                      <div className="muted small">{b.progress.percent}%</div>
                    )}
                  </td>
                  <td>
                    {b.n_reviews} · {b.dataset}, {b.reviews}
                  </td>
                  <td className="num">{formatNumber(b.n_pages)}</td>
                  <td className="num">{formatNumber(b.n_links)}</td>
                  <td className="num">
                    {b.n_calls ? formatNumber(b.n_calls) : '—'}
                    {b.n_failed_calls > 0 && (
                      <div className="muted small">
                        {formatNumber(b.n_failed_calls)} not answered at first
                      </div>
                    )}
                    {b.n_never_answered > 0 && (
                      <div className="error small">
                        {formatNumber(b.n_never_answered)} never answered
                      </div>
                    )}
                    {b.n_rerun > 0 && (
                      <div className="muted small">
                        {formatNumber(b.n_rerun)} review(s) run again
                      </div>
                    )}
                  </td>
                  <td>
                    {formatDateTime(b.created_at)}
                    <div className="muted small">{b.created_by}</div>
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      </section>

      {build && <BuildDetail build={build} />}
    </div>
  )
}

// WeKnora's wiki builder reads this many characters of each file (f/dhr/O2/kb_settings.py;
// 32,768 before our patched WeKnora image of 1 Dec 2026, so older builds read less).
const WIKI_READ_LIMIT = 300000

function BuildDetail({ build }: { build: Build }) {
  const types = Object.entries(build.pages_by_type).sort((a, b) => b[1] - a[1])
  const total = types.reduce((n, [, c]) => n + c, 0)
  const kb = build.settings.knowledge_base // undefined for builds from before 25 Nov 2026
  return (
    <section>
      <h2>{build.name}</h2>
      {build.status_note && <p className="note">{build.status_note}</p>}
      {build.progress && (build.status === 'building' || build.status === 'uploading') && (
        <div className="progress">
          <div
            className="progress-bar"
            role="progressbar"
            aria-valuenow={build.progress.percent}
            aria-valuemin={0}
            aria-valuemax={100}
          >
            <span style={{ width: `${build.progress.percent}%` }} />
          </div>
          <p className="small">
            {build.progress.line}
            <span className="muted"> · checked {formatDateTime(build.progress.at)}</span>
          </p>
        </div>
      )}
      <dl className="facts">
        <dt>Status</dt>
        <dd>
          <span className={`status status-${build.status}`}>{STATUS_TEXT[build.status]}</span>
          {build.finished_at && ` · finished ${formatDateTime(build.finished_at)}`}
        </dd>
        <dt>Reviews</dt>
        <dd>
          {build.n_reviews} from {build.dataset} ({build.reviews})
          {build.n_files > build.n_reviews && (
            <span className="muted"> · uploaded as {formatNumber(build.n_files)} files</span>
          )}
        </dd>
        <dt>Chunking</dt>
        <dd>
          {kb
            ? `${kb.chunk_strategy}, ${formatNumber(kb.chunk_size)} characters, ${formatNumber(kb.chunk_overlap)} overlap${kb.chunk_separators?.length ? `, separators ${kb.chunk_separators.map((s) => JSON.stringify(s)).join(' ')}` : ''}`
            : "WeKnora's defaults"}
        </dd>
        <dt>Knowledge graph</dt>
        <dd>{kb?.knowledge_graph ? 'on (see the Knowledge graph tab)' : 'off'}</dd>
        {kb &&
        (kb.ingest_batch_size ||
          kb.ingest_map_parallel ||
          kb.ingest_reduce_parallel ||
          kb.ingest_max_inflight) ? (
          <>
            <dt>Throughput</dt>
            <dd className="small">
              batch {kb.ingest_batch_size || 'default'} · read {kb.ingest_map_parallel || 'default'}{' '}
              · write {kb.ingest_reduce_parallel || 'default'} · batches{' '}
              {kb.ingest_max_inflight || 'default'}
            </dd>
          </>
        ) : null}
        <dt>Template labels</dt>
        <dd>
          {GUIDANCES[build.settings.template_guidance ?? 'none'] ??
            build.settings.template_guidance}
        </dd>
        <dt>Granularity</dt>
        <dd>{build.settings.granularity ?? 'standard'}</dd>
        <dt>Model</dt>
        <dd>
          <code>{build.model}</code>
        </dd>
        <dt>Last saved</dt>
        <dd>{formatDateTime(build.saved_at)}</dd>
        <dt>Code</dt>
        <dd className="mono small">{build.git_commit ?? '—'}</dd>
      </dl>

      {total > 0 && (
        <>
          <h3>Pages by type</h3>
          <div className="type-bar" role="img" aria-label="Pages by type">
            {types.map(([t, n]) => (
              <span
                key={t}
                style={{ flexGrow: n, background: typeColour(t) }}
                title={`${t}: ${n}`}
              />
            ))}
          </div>
          <ul className="legend">
            {types.map(([t, n]) => (
              <li key={t}>
                <span className="swatch" style={{ background: typeColour(t) }} /> {t}{' '}
                <span className="muted">{n}</span>
              </li>
            ))}
          </ul>
        </>
      )}

      <h3>Reviews in this wiki</h3>
      <div className="table-wrap">
        <table className="table">
          <thead>
            <tr>
              <th>Review</th>
              <th>Copy</th>
              <th>WeKnora</th>
              <th className="num">Characters</th>
              <th className="num">Joined</th>
              <th className="num">Pages citing it</th>
            </tr>
          </thead>
          <tbody>
            {build.documents.map((d) => (
              <tr key={d.doc_id}>
                <td>{d.doc_id}</td>
                <td>{d.dataset}</td>
                <td>
                  <span className={`status parse-${d.parse_status ?? 'none'}`}>
                    {d.parse_status ?? 'not uploaded'}
                  </span>
                  {d.error_message && <div className="error small">{d.error_message}</div>}
                </td>
                <td className="num">
                  {formatNumber(d.n_chars)}
                  {d.n_chars > WIKI_READ_LIMIT && <span className="muted"> *</span>}
                </td>
                <td className="num">{d.n_joined}</td>
                <td className="num">{d.n_pages}</td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
      <p className="muted small">
        Joined: paragraphs rejoined across a page break before upload. * WeKnora’s wiki reads only
        the first {formatNumber(WIKI_READ_LIMIT)} characters of each review, so its pages come from
        the start of this one.
      </p>

      <ModelCallHistory build={build} />

      <h3>Deleting this wiki</h3>
      <p className="small">
        To delete it completely (WeKnora’s knowledge base, its pages and knowledge graph, the copy
        shown here, and the model job it left running on Blythe), run{' '}
        <code>f/dhr/O2/delete_wiki</code> in Windmill with <code>{build.instance_id}</code> as both{' '}
        <code>instance_id</code> and <code>confirm</code>. Only {build.created_by}, who made it,
        can.
      </p>

      <details className="instructions">
        <summary>The instructions this build gave WeKnora</summary>
        <h4>What to make pages for</h4>
        <pre>{build.settings.extraction_instructions ?? '—'}</pre>
        <h4>How to write them</h4>
        <pre>{build.settings.content_instructions ?? '—'}</pre>
        {kb?.graph_instructions && (
          <>
            <h4>What to put in the knowledge graph</h4>
            <pre>{kb.graph_instructions}</pre>
          </>
        )}
      </details>
    </section>
  )
}

function formatSeconds(s: number | null | undefined): string {
  if (s === null || s === undefined) return '—'
  if (s < 60) return `${s.toFixed(1)} s`
  if (s < 3600) return `${Math.round(s / 60)} min`
  return `${(s / 3600).toFixed(1)} h`
}

const CALL_STATUS: Record<string, { text: string; cls: string }> = {
  ok: { text: 'answered', cls: 'status-built' },
  error: { text: 'failed', cls: 'status-failed' },
  timeout: { text: 'timed out', cls: 'status-building' },
}
const FIRST_ROWS = 50

// Every model call the build made (29 Nov 2026): totals per wiki step, then the calls.
function ModelCallHistory({ build }: { build: Build }) {
  const [calls, setCalls] = useState<ModelCalls | null>(null)
  const [error, setError] = useState<string | null>(null)
  const [showAll, setShowAll] = useState(false)
  useEffect(() => {
    setCalls(null)
    setError(null)
    setShowAll(false)
    let current = true
    backend
      .model_calls({ instance_id: build.instance_id })
      .then((c: ModelCalls) => current && setCalls(c))
      .catch((e: unknown) => current && setError(errorMessage(e)))
    return () => {
      current = false
    }
  }, [build.instance_id, build.n_calls])

  return (
    <>
      <h3>Model calls</h3>
      {error && <p className="error">Couldn’t load the model calls: {error}</p>}
      {!error && !calls && <p className="muted small">Loading…</p>}
      {calls && calls.calls === 0 && (
        <p className="small">
          None recorded yet. Calls are copied in at every check while the build runs. For a build
          from before 29 Nov 2026, {build.created_by} can fetch them by running{' '}
          <code>f/dhr/O2/model_calls</code> in Windmill with <code>{build.instance_id}</code>.
        </p>
      )}
      {calls && calls.calls > 0 && (
        <>
          <p className="small">
            {formatNumber(calls.calls)} calls
            {calls.failed > 0 && (
              <span className="muted"> ({formatNumber(calls.failed)} not answered at first</span>
            )}
            {calls.failed > 0 && calls.never_answered > 0 && (
              <span className="error">, {formatNumber(calls.never_answered)} never answered</span>
            )}
            {calls.failed > 0 && calls.never_answered === 0 && ', all answered later'}
            {calls.failed > 0 && ')'} · {formatNumber(calls.prompt_tokens)} tokens in,{' '}
            {formatNumber(calls.completion_tokens)} out · {formatDateTime(calls.first)} to{' '}
            {formatDateTime(calls.last)}
          </p>
          {calls.matched.some((m) => m !== 'tag') && (
            <p className="note small">
              This build is from before calls were tagged, so its calls were matched by who ran it,
              its model and when it ran.
              {calls.matched.includes('time-shared') &&
                ' Another build of theirs on the same model ran at the same time, so some of these calls may be that build’s.'}
            </p>
          )}
          <div className="table-wrap">
            <table className="table">
              <thead>
                <tr>
                  <th>Wiki step</th>
                  <th className="num">Calls</th>
                  <th className="num">Not answered at first</th>
                  <th className="num">Never answered</th>
                  <th className="num">Tokens in</th>
                  <th className="num">Tokens out</th>
                  <th className="num">Time (total)</th>
                </tr>
              </thead>
              <tbody>
                {calls.steps.map((s) => (
                  <tr key={s.purpose}>
                    <td>{CALL_STEPS[s.purpose] ?? s.purpose}</td>
                    <td className="num">{formatNumber(s.calls)}</td>
                    <td className="num">{s.failed ? formatNumber(s.failed) : '—'}</td>
                    <td className={`num${s.never_answered ? ' error' : ''}`}>
                      {s.never_answered ? formatNumber(s.never_answered) : '—'}
                    </td>
                    <td className="num">{formatNumber(s.prompt_tokens)}</td>
                    <td className="num">{formatNumber(s.completion_tokens)}</td>
                    <td className="num">{formatSeconds(s.seconds)}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
          <p className="muted small">
            Time includes waiting: for a GPU, and behind other calls the model was already
            answering. A call not answered at first (usually: no GPU yet) is sent again by WeKnora
            until it is answered; “never answered” counts the ones that weren’t. A build isn’t
            marked built while a review is missing work: that review is run again first.
          </p>

          <details className="instructions">
            <summary>
              The calls, newest first
              {calls.shown < calls.calls && ` (the latest ${formatNumber(calls.shown)})`}
            </summary>
            <div className="table-wrap">
              <table className="table">
                <thead>
                  <tr>
                    <th>Sent</th>
                    <th>Wiki step</th>
                    <th>Outcome</th>
                    <th className="num">Tokens in</th>
                    <th className="num">Tokens out</th>
                    <th className="num">Time</th>
                    <th>Model job</th>
                  </tr>
                </thead>
                <tbody>
                  {(showAll ? calls.latest : calls.latest.slice(0, FIRST_ROWS)).map((c) => (
                    <tr key={c.id}>
                      <td className="small">{formatDateTime(c.at)}</td>
                      <td className="small">{CALL_STEPS[c.purpose] ?? c.purpose}</td>
                      <td>
                        <span className={`status ${CALL_STATUS[c.status]?.cls ?? ''}`}>
                          {CALL_STATUS[c.status]?.text ?? c.status}
                        </span>
                        {c.failure && <div className="error small">{c.failure}</div>}
                      </td>
                      <td className="num">{formatNumber(c.prompt_tokens)}</td>
                      <td className="num">{formatNumber(c.completion_tokens)}</td>
                      <td className="num">{formatSeconds(c.seconds)}</td>
                      <td className="mono small">{c.run_id ?? '—'}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
            {!showAll && calls.latest.length > FIRST_ROWS && (
              <button className="link-button" onClick={() => setShowAll(true)}>
                Show all {formatNumber(calls.latest.length)}
              </button>
            )}
          </details>
        </>
      )}
    </>
  )
}

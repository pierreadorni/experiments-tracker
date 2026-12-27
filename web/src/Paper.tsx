import { Download } from 'lucide-react';

export type PaperView = {
  version: number;
  created_at: number;
  compiled: boolean;
  pages?: number;
  references_page?: number | null;
  words: number;
  figures: number;
  tables: number;
  citations: number;
  todos: number;
  problems?: string[];
  // The Strategist's newest verdict; absent from executors that predate page reviews.
  review?: {
    version: number;
    current: boolean;
    verdict: string;
    blockers: string[];
  } | null;
};
export type PaperFile = {
  blob_id: string;
  kind: string;
  name: string;
  page?: number;
  available: boolean;
};

const count = (value: number, one: string, many = one + 's') =>
  `${value} ${value === 1 ? one : many}`;

/** The run's current paper as the reader sees it: its compiled pages, counts and files. */
export function Paper({
  paper,
  files,
  saved,
}: {
  paper?: PaperView | null;
  files: PaperFile[];
  saved: (seconds: number) => string;
}) {
  const pages = files
    .filter((f) => f.kind === 'page' && f.available)
    .sort((a, b) => (a.page ?? 0) - (b.page ?? 0));
  const pdf = files.find((f) => f.kind === 'file');
  const source = files.find((f) => f.kind === 'source' && f.available);
  if (!paper && !pdf) return null;
  const review = paper?.review;
  const total = paper?.pages ?? pages.length;
  const facts = paper && [
    `Version ${paper.version}`,
    ...(paper.pages ? [count(paper.pages, 'page')] : []),
    count(paper.words, 'word'),
    count(paper.figures, 'figure'),
    count(paper.tables, 'table'),
    count(paper.citations, 'work cited', 'works cited'),
    ...(paper.todos ? [count(paper.todos, 'TODO mark')] : []),
  ];
  return (
    <section className="autopilot-paper" aria-labelledby="autopilot-paper-heading">
      <header>
        <h3 id="autopilot-paper-heading">Paper</h3>
        {pdf?.available && (
          <a className="secondary" href={`/api/blobs/${pdf.blob_id}`} download="paper.pdf">
            <Download size={16} />
            Download PDF
          </a>
        )}
        {source && (
          <a className="secondary" href={`/api/blobs/${source.blob_id}`} download={source.name}>
            <Download size={16} />
            Download LaTeX sources
          </a>
        )}
      </header>
      {paper && facts && (
        <p className="muted">
          {facts.join(' · ')}. Saved {saved(paper.created_at)}.
        </p>
      )}
      {paper && !paper.compiled && (
        <p className="muted">
          This version was saved as text only. Its pages appear here once Autopilot publishes a
          compiled version.
        </p>
      )}
      {pdf && !pdf.available && (
        <p className="muted">The saved paper is unavailable for download.</p>
      )}
      {pages.length > 0 && (
        <ol className="autopilot-pages" tabIndex={0} aria-label="Pages of the current paper">
          {pages.map((page) => (
            <li key={page.blob_id}>
              <a
                href={`/api/blobs/${page.blob_id}`}
                target="_blank"
                rel="noreferrer"
                aria-label={`Open page ${page.page} at full size`}
              >
                <img
                  src={`/api/blobs/${page.blob_id}`}
                  alt={`Page ${page.page} of the current paper`}
                  loading="lazy"
                />
              </a>
              <span className="muted small">
                Page {page.page} of {total}
              </span>
            </li>
          ))}
        </ol>
      )}
      {review && review.verdict !== 'not_reviewed' && (
        <>
          <p>
            <strong>
              {review.verdict === 'ready'
                ? `Review: version ${review.version} is ready for your final check.`
                : `Review: version ${review.version} needs ${count(review.blockers.length, 'major fix', 'major fixes')}.`}
            </strong>
            {!review.current && ' The version shown is newer and not reviewed yet.'}
          </p>
          {review.blockers.length > 0 && (
            <ol>
              {review.blockers.map((blocker) => (
                <li key={blocker}>{blocker}</li>
              ))}
            </ol>
          )}
        </>
      )}
      {!!paper?.problems?.length && (
        <>
          <p className="muted">Problems found while compiling:</p>
          <ul>
            {paper.problems.map((problem) => (
              <li key={problem}>{problem}</li>
            ))}
          </ul>
        </>
      )}
    </section>
  );
}

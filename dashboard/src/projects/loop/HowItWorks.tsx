import { useId, type CSSProperties } from 'react';
import { Button, Dialog } from '../../components/ui';

/**
 * "How it works": the loop as a diagram plus the three promises. Inline SVG
 * coloured from theme tokens, so it reads in both themes. Wide screens get
 * the left-to-right drawing; phones get the same steps stacked, so the text
 * never shrinks below a readable size.
 */

export const HOW_IT_WORKS_LABEL =
  'An agent writes the change. A different agent reviews it. If it finds problems, the agent fixes them and it is reviewed again. When the reviewer finds nothing, you merge.';

const box: CSSProperties = { fill: 'var(--surface)', stroke: 'var(--border-strong)' };
const doneBox: CSSProperties = {
  fill: 'var(--success-subtle)',
  stroke: 'color-mix(in srgb, var(--success) 40%, transparent)',
};
const title: CSSProperties = { fill: 'var(--text-primary)' };
const body: CSSProperties = { fill: 'var(--text-secondary)' };
const num: CSSProperties = { fill: 'var(--brand)' };
const good: CSSProperties = { fill: 'var(--success)' };
const bad: CSSProperties = { fill: 'var(--danger)' };

function Markers({ id }: { id: string }) {
  return (
    <defs>
      <marker id={`${id}-n`} viewBox="0 0 10 10" refX="9" refY="5" markerWidth="7" markerHeight="7" orient="auto-start-reverse">
        <path d="M0 0 10 5 0 10z" style={{ fill: 'var(--text-secondary)' }} />
      </marker>
      <marker id={`${id}-r`} viewBox="0 0 10 10" refX="9" refY="5" markerWidth="7" markerHeight="7" orient="auto-start-reverse">
        <path d="M0 0 10 5 0 10z" style={bad} />
      </marker>
      <marker id={`${id}-g`} viewBox="0 0 10 10" refX="9" refY="5" markerWidth="7" markerHeight="7" orient="auto-start-reverse">
        <path d="M0 0 10 5 0 10z" style={good} />
      </marker>
    </defs>
  );
}

function WideDiagram() {
  const id = useId().replace(/:/g, '');
  return (
    <svg role="img" aria-label={HOW_IT_WORKS_LABEL} viewBox="0 0 976 270" className="hidden h-auto w-full sm:block" fontFamily="var(--font-sans)">
      <Markers id={id} />
      <rect x="2" y="30" width="264" height="112" rx="12" style={box} />
      <text x="24" y="64" fontSize="13" fontWeight="600" style={num}>1</text>
      <text x="24" y="88" fontSize="16" fontWeight="600" style={title}>An agent writes it</text>
      <text x="24" y="112" fontSize="13" style={body}>From the ticket, with your checklist</text>
      <text x="24" y="130" fontSize="13" style={body}>of mistakes to avoid</text>

      <rect x="356" y="30" width="264" height="112" rx="12" style={box} />
      <text x="378" y="64" fontSize="13" fontWeight="600" style={num}>2</text>
      <text x="378" y="88" fontSize="16" fontWeight="600" style={title}>A different agent reviews it</text>
      <text x="378" y="112" fontSize="13" style={body}>One you trust, that did not</text>
      <text x="378" y="130" fontSize="13" style={body}>write the code</text>

      <rect x="710" y="30" width="264" height="112" rx="12" style={doneBox} />
      <text x="732" y="64" fontSize="13" fontWeight="600" style={good}>3</text>
      <text x="732" y="88" fontSize="16" fontWeight="600" style={title}>You merge it</text>
      <text x="732" y="112" fontSize="13" style={body}>On GitHub, when you are ready.</text>
      <text x="732" y="130" fontSize="13" style={body}>Nothing merges without you.</text>

      <line x1="270" y1="86" x2="350" y2="86" strokeWidth="2" style={{ stroke: 'var(--text-secondary)' }} markerEnd={`url(#${id}-n)`} />
      <line x1="624" y1="86" x2="704" y2="86" strokeWidth="2" style={{ stroke: 'var(--success)' }} markerEnd={`url(#${id}-g)`} />
      <text x="664" y="20" textAnchor="middle" fontSize="12" fontWeight="600" style={good}>Found nothing</text>

      <path d="M488 146 V206 H134 V150" fill="none" strokeWidth="2" style={{ stroke: 'var(--danger)' }} markerEnd={`url(#${id}-r)`} />
      <text x="311" y="230" textAnchor="middle" fontSize="13" fontWeight="600" style={bad}>Found problems</text>
      <text x="311" y="250" textAnchor="middle" fontSize="13" style={body}>The agent fixes them and it is reviewed again</text>
    </svg>
  );
}

function StackedDiagram() {
  const id = useId().replace(/:/g, '');
  return (
    <svg role="img" aria-label={HOW_IT_WORKS_LABEL} viewBox="0 0 340 478" className="h-auto w-full sm:hidden" fontFamily="var(--font-sans)">
      <Markers id={id} />
      <rect x="2" y="2" width="282" height="96" rx="12" style={box} />
      <text x="20" y="30" fontSize="13" fontWeight="600" style={num}>1</text>
      <text x="20" y="52" fontSize="16" fontWeight="600" style={title}>An agent writes it</text>
      <text x="20" y="72" fontSize="13" style={body}>From the ticket, with your checklist</text>
      <text x="20" y="89" fontSize="13" style={body}>of mistakes to avoid</text>

      <line x1="143" y1="100" x2="143" y2="144" strokeWidth="2" style={{ stroke: 'var(--text-secondary)' }} markerEnd={`url(#${id}-n)`} />

      <rect x="2" y="150" width="282" height="96" rx="12" style={box} />
      <text x="20" y="178" fontSize="13" fontWeight="600" style={num}>2</text>
      <text x="20" y="200" fontSize="16" fontWeight="600" style={title}>A different agent reviews it</text>
      <text x="20" y="220" fontSize="13" style={body}>One you trust, that did not</text>
      <text x="20" y="237" fontSize="13" style={body}>write the code</text>

      <line x1="143" y1="248" x2="143" y2="316" strokeWidth="2" style={{ stroke: 'var(--success)' }} markerEnd={`url(#${id}-g)`} />
      <text x="154" y="287" fontSize="12" fontWeight="600" style={good}>Found nothing</text>

      <path d="M286 198 H318 V50 H292" fill="none" strokeWidth="2" style={{ stroke: 'var(--danger)' }} markerEnd={`url(#${id}-r)`} />

      <rect x="2" y="322" width="282" height="96" rx="12" style={doneBox} />
      <text x="20" y="350" fontSize="13" fontWeight="600" style={good}>3</text>
      <text x="20" y="372" fontSize="16" fontWeight="600" style={title}>You merge it</text>
      <text x="20" y="392" fontSize="13" style={body}>On GitHub, when you are ready.</text>
      <text x="20" y="409" fontSize="13" style={body}>Nothing merges without you.</text>

      <text x="2" y="450" fontSize="13" fontWeight="600" style={bad}>Found problems</text>
      <text x="2" y="469" fontSize="13" style={body}>The agent fixes them and it is reviewed again</text>
    </svg>
  );
}

const PROMISES = [
  {
    title: "It can't run up a bill",
    text: 'You set a budget. When it runs out, the loop stops and asks you whether to give it more.',
  },
  {
    title: "It can't approve itself",
    text: 'Only a reviewer on your trusted list counts, and never the agent that wrote the code.',
  },
  {
    title: 'It gets better over time',
    text: 'Mistakes reviewers keep catching are suggested for your checklist, so agents stop making them.',
  },
];

export function HowItWorksDiagram() {
  return (
    <>
      <WideDiagram />
      <StackedDiagram />
    </>
  );
}

export function Promises() {
  return (
    <ul className="m-0 grid list-none grid-cols-[repeat(auto-fit,minmax(min(100%,280px),1fr))] gap-3 p-0">
      {PROMISES.map((p) => (
        <li key={p.title} className="flex flex-col gap-1 rounded-lg bg-bg-sunken p-4">
          <span className="text-base font-semibold text-text-primary">{p.title}</span>
          <span className="text-base leading-normal text-text-secondary">{p.text}</span>
        </li>
      ))}
    </ul>
  );
}

/** The diagram on a link from the page header, once setup is done. */
export function HowItWorksDialog({ open, onClose }: { open: boolean; onClose: () => void }) {
  const titleId = useId();
  return (
    <Dialog open={open} onClose={onClose} titleId={titleId} className="max-h-[calc(100dvh-2rem)] !max-w-4xl overflow-y-auto">
      <h2 id={titleId} className="mb-1 !text-xl text-text-primary">How it works</h2>
      <p className="mb-5 text-base leading-relaxed text-text-secondary">
        A Review Loop gives a ticket to an agent, has a different agent review the work, and repeats until the reviewer finds nothing. Problems are caught before they reach your code, and you are asked only when a decision is yours.
      </p>
      <div className="flex flex-col gap-5">
        <HowItWorksDiagram />
        <Promises />
      </div>
      <div className="mt-6 flex justify-end">
        <Button variant="secondary" onClick={onClose}>
          Close
        </Button>
      </div>
    </Dialog>
  );
}

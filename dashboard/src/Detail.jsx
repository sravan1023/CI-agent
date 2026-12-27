import React, { useEffect, useId, useState } from 'react'
import { ArrowLeft, ArrowUpRight, ChevronDown, ExternalLink, GitBranch, Link2, TriangleAlert } from 'lucide-react'
import { Badge, Commit } from './common'

function References({ ids, prefix }) {
  return <div className="references">{ids.map((id, index) => id
    ? <a key={index} href={'#' + prefix + '/' + encodeURIComponent(id)}>{id}<ArrowUpRight size={13}/></a>
    : <span key={index} className="muted">Missing run</span>)}</div>
}

const sections = {
  cause: 'Root cause', evidence: 'Evidence', suspects: 'Ranked suspects',
  hypotheses: 'Hypotheses', experiments: 'Experiments', candidates: 'Candidate history',
}

function Section({ name, prefix, status, children }) {
  return <section className={'panel section ' + name} id={prefix + '/section-' + name} tabIndex={-1}>
    <div className="sectionHeading"><h2>{sections[name]}</h2>{status && <Badge value={status}/>}</div>
    {children}
  </section>
}

function Fold({ title, children, open=false }) {
  return <details open={open}><summary>{title}<ChevronDown size={16}/></summary>{children}</details>
}

function Evidence({ failure, prefix, anchor }) {
  return <Section name="evidence" prefix={prefix}>
    {failure.evidence.length === 0 && <p className="muted">No log excerpt was captured.</p>}
    {failure.evidence.map((item, index) => <div key={index}>
      <small>{item.source} · {item.location}</small><pre>{item.excerpt}</pre>
    </div>)}
    {failure.sources.map(item => <div id={prefix + '/' + encodeURIComponent(item.id)} key={item.id}
      className={anchor === encodeURIComponent(item.id) ? 'linked' : undefined}>
      <Fold title={item.id + ' · ' + item.location} open={anchor === encodeURIComponent(item.id)}>
        {item.excerpt ? <pre>{item.excerpt}</pre> : <p className="muted">Source excerpt unavailable.</p>}
      </Fold>
    </div>)}
  </Section>
}

function Experiments({ failure, prefix, anchor }) {
  return <Section name="experiments" prefix={prefix}>
    {failure.comparisons.map((comparison, index) => <div className="comparison" key={index}>
      <strong>{comparison.factor} comparison</strong><References ids={comparison.runs} prefix={prefix}/>
      <p>{comparison.falsifier}</p>
    </div>)}
    {!failure.runs.length && <p className="muted">No experiments recorded.</p>}
    {failure.runs.map(run => <div key={run.id} id={prefix + '/' + encodeURIComponent(run.id)}
      className={anchor === encodeURIComponent(run.id) ? 'record linked' : 'record'}>
      <div className="row"><strong>{run.id} · {run.role.replaceAll('_', ' ')}</strong><Badge value={run.outcome}/></div>
      <Commit sha={run.revision}/>{run.detail && <p>{run.detail}</p>}
      {run.log && <Fold title="Run output"><pre>{run.log}</pre></Fold>}
    </div>)}
  </Section>
}

const checks = {target: 'Target test', related: 'Related tests', suite: 'Full suite', lint: 'Lint', typecheck: 'Static analysis'}

function CheckOutput({ result, id }) {
  return <div id={id} className={'output ' + result.status} role="region" aria-label="Check output">
    <strong>{checks[result.kind]} · {result.side}</strong>
    {result.seconds != null && <p>{result.seconds}s {result.collected > 0 &&
      ' · ' + result.collected + ' collected · ' + result.started + ' started'}</p>}
    {result.reason && <p>{result.reason}</p>}
    {result.failures.map((node, index) => <p key={index}>Failed · {node || 'Collection'}</p>)}
    {result.skips.map((node, index) => <p key={index}>Skipped · {node}</p>)}
    {result.log ? <pre>{result.log}</pre> : <p className="muted">No output recorded.</p>}
  </div>
}

function Validation({ validation }) {
  const [selected, setSelected] = useState(null)
  const outputId = useId()
  return <div className="validation">
    <div className="row"><h3>Validation</h3><Badge value={validation.status}/></div>
    <p>{validation.reason}</p>
    <p>Target recovered · {validation.recovered == null ? 'Undetermined' : validation.recovered ? 'Yes' : 'No'}</p>
    <table><thead><tr><th scope="col">Check</th><th scope="col">Baseline</th><th scope="col">Candidate</th></tr></thead>
      <tbody>{Object.entries(checks).map(([kind, label]) => <React.Fragment key={kind}>
        <tr>
          <th scope="row">{label}</th>
          {['baseline', 'candidate'].map(side => {
            const result = validation.checks.find(item => item.side === side && item.kind === kind)
            return <td key={side}>{result
              ? <button aria-expanded={selected === result} aria-controls={selected === result ? outputId : undefined}
                  aria-label={side + ' ' + label + ' ' + result.status}
                  onClick={() => setSelected(selected === result ? null : result)}><Badge value={result.status}/></button>
              : <span className="muted">Missing</span>}</td>
          })}
        </tr>
        {selected?.kind === kind && <tr className="checkDetail"><td colSpan={3}>
          <CheckOutput result={selected} id={outputId}/>
        </td></tr>}
      </React.Fragment>)}</tbody>
    </table>
  </div>
}

function Candidates({ failure, prefix }) {
  const items = new Map(failure.candidates.map(item => [item.id, item]))
  for (const validation of failure.validations) {
    if (!items.has(validation.candidate_id)) items.set(validation.candidate_id, {id: validation.candidate_id, patch_digest: validation.patch_digest})
  }
  return <Section name="candidates" prefix={prefix}>
    {!items.size && <p className="muted">No patch proposed.</p>}
    {[...items.values()].map(item => {
      const results = failure.validations.filter(validation => validation.candidate_id === item.id && validation.patch_digest === item.patch_digest)
      return <div className="record" key={item.id}>
        <strong>{item.path || item.id}</strong>
        <small className="digest">SHA-256 · {item.patch_digest}</small>
        <p>{item.rationale}</p>
        {item.diff ? <pre className="diff">{item.diff.replace(/\n$/, '').split('\n').map((line, index) =>
          <span key={index} className={line.startsWith('+') ? 'added' : line.startsWith('-') ? 'removed' : ''}>{line + '\n'}</span>
        )}</pre> : <p className="muted">Review diff unavailable.</p>}
        {!results.length && <p className="muted">Validation unavailable.</p>}
        {results.map(validation => <Validation validation={validation} key={validation.id}/>)}
      </div>
    })}
  </Section>
}

function Failure({ failure, anchor, steps }) {
  const prefix = encodeURIComponent(failure.id)
  const cause = failure.cause
  return <div className="sections" id={prefix}>
    <div className="failureHeading">
      <h2>{failure.test_id || failure.case_name || failure.id}</h2>
      <div className="meta"><span>{failure.category || 'Unknown category'}</span><span>{failure.step || steps.join(', ') || 'Step unavailable'}</span></div>
    </div>
    <Section name="cause" prefix={prefix} status={failure.diagnosis || 'unresolved'}>
      {cause && <strong className="path">{cause.path}:{cause.start}{cause.end !== cause.start && '–' + cause.end}</strong>}
      {cause?.statement && cause.statement !== failure.reason && <p>{cause.statement}</p>}
      <p>{failure.reason || (!cause && 'No diagnosis recorded.')}</p>
      {cause && <References prefix={prefix} ids={cause.controls}/>}
      {failure.next_experiment && <p>Next check · {failure.next_experiment}</p>}
      {(failure.exception || failure.message) && <pre>{[failure.exception, failure.message].filter(Boolean).join(' · ')}</pre>}
    </Section>
    <Evidence {...{failure, prefix, anchor}}/>
    <Section name="suspects" prefix={prefix}>
      {!failure.suspects.length && <p className="muted">No source locations ranked.</p>}
      {failure.suspects.map(item => <div className="record" key={item.path}>
        <div className="row"><strong className="path">{item.path}</strong>{item.score != null && <small>{item.score} points</small>}</div>
        {item.reasons.map((reason, index) => <p key={index}>{reason}</p>)}
      </div>)}
    </Section>
    <Section name="hypotheses" prefix={prefix}>
      {!failure.hypotheses.length && <p className="muted">No hypotheses recorded.</p>}
      {failure.hypotheses.map(item => <div className="record" key={item.hypothesis_id}>
        <div className="row"><strong>{item.mechanism || item.hypothesis_id}</strong><Badge value={item.state}/></div>
        <p>{item.reason}</p><References ids={item.references} prefix={prefix}/>
        {!!item.conflicts.length && <><p>Conflicting evidence</p><References ids={item.conflicts} prefix={prefix}/></>}
      </div>)}
    </Section>
    <Experiments {...{failure, prefix, anchor}}/>
    <Candidates failure={failure} prefix={prefix}/>
  </div>
}

export default function Detail({ job, query }) {
  const [hash, setHash] = useState(location.hash)
  const [id, anchor] = hash.slice(1).split('/')
  const selected = id ? job.failures.find(item => encodeURIComponent(item.id) === id) : job.failures[0]
  useEffect(() => {
    const sync = () => setHash(location.hash)
    window.addEventListener('hashchange', sync)
    return () => window.removeEventListener('hashchange', sync)
  }, [])
  useEffect(() => {
    document.title = (job.job || 'Investigation') + ' · CI Agent'
    if (!id) return
    const target = document.getElementById(anchor ? id + '/' + anchor : id)
    if (anchor?.startsWith('section-')) target?.focus({preventScroll: true})
    target?.scrollIntoView({block: anchor && !anchor.startsWith('section-') ? 'center' : 'start'})
  }, [id, anchor, job])
  return <>
    <a className="back" href={'/' + query}><ArrowLeft size={15}/>Investigations</a>
    <div className="heading detailTitle"><h1>{job.job || 'Job ' + job.job_id}</h1>
      {!job.demo && job.repository.includes('/') &&
        <a className="button" href={'https://github.com/' + job.repository + '/actions/runs/' + job.run + '/job/' + job.job_id}
          rel="noreferrer" target="_blank">GitHub Actions<ExternalLink size={14}/></a>}</div>
    <div className="meta"><strong>{job.repository}</strong><span><GitBranch size={15}/>{job.branch || 'Branch unavailable'}</span>
      <Commit sha={job.sha}/><span>Run #{job.run}</span><span>Attempt {job.attempt}</span>
      <span>{new Date(job.updated * 1000).toLocaleString()}</span>
    </div>
    {job.error && <div className="notice"><TriangleAlert size={18}/>{job.error}</div>}
    {job.diagnostics.length > 0 && <Fold title={'Investigation notes (' + job.diagnostics.length + ')'}>
      {job.diagnostics.map((note, index) => <p key={index}>{note}</p>)}
    </Fold>}
    {!job.failures.length ? <div className="empty panel"><h2>{job.state === 'done' ? 'Failure evidence unavailable' : 'Investigation ' + job.state}</h2>
      <p>{job.diagnostics[0] || 'No failure details have been recorded.'}</p></div> :
      <div className="detailLayout">
        <aside>
          <nav aria-label="Failures" className="failureList"><h3>Failures <span>{job.failures.length}</span></h3>
          {job.failures.map(item => <a key={item.id} href={'#' + encodeURIComponent(item.id)}
            aria-current={item === selected ? 'location' : undefined}>
            <div className="row"><strong>{item.id}</strong><Link2 size={15}/></div>
            <span>{item.test_id || item.case_name || item.category}</span>
            <div className="badges"><Badge value={item.diagnosis || 'unresolved'}/>{item.fix_status && item.fix_status !== 'none' && <Badge value={item.fix_status}/>}</div>
          </a>)}</nav>
          {selected && <nav aria-label="Failure sections" className="sectionNav">
            {Object.entries(sections).map(([name, title]) => <a key={name}
              href={'#' + encodeURIComponent(selected.id) + '/section-' + name}
              aria-current={anchor === 'section-' + name ? 'location' : undefined}>
              {title}<ArrowUpRight size={13}/>
            </a>)}
          </nav>}
        </aside>
        {selected ? <Failure key={selected.id} failure={selected} anchor={anchor} steps={job.steps}/> : <p>Failure unavailable.</p>}
      </div>}
  </>
}

import React, { useEffect, useState } from 'react'
import { createRoot } from 'react-dom/client'
import {
  AlertCircle, ArrowLeft, ArrowRight, BookOpen, ChevronDown, ChevronLeft, ChevronRight,
  CircleX, CodeXml, FileSearch, GitBranch, Layers, ListFilter, LockKeyhole,
  RefreshCw, Search, ShieldCheck, X
} from 'lucide-react'
import '@fontsource-variable/inter'
import { Badge, Commit } from './common'
import Detail from './Detail'
import './style.css'

function Header({ viewer, demo }) {
  return <header><div className="wrapper top">
    <a className="brand" href="/"><span className="mark"><CodeXml size={22} strokeWidth={2.5}/></span>CI Agent</a>
    <a className="nav" href="/">Investigations</a>
    <div className="identity"><span className="readonly"><LockKeyhole size={14}/>{demo ? 'Demo data' : 'Read only'}</span>
      {viewer && <span className="avatar" aria-label={'Viewer ' + viewer} title={viewer}>{viewer.slice(0, 2).toUpperCase()}</span>}
    </div>
  </div></header>
}

function Filter({ name, label, value, choices, onChange, icon: Icon }) {
  const text = Object.hasOwn(choices, value) ? choices[value] : value
  return <label title={text || label} className={'select ' + (value ? 'active' : '')}>
    <Icon size={16}/><span className="regular">{text || label}</span>
    <span className="compact">{text || {repository:'Repo', branch:'Branch', status:'Status'}[name]}</span>
    <ChevronDown size={15}/>
    <select aria-label={label} value={value || ''} onChange={event => onChange(name, event.target.value)}>
      <option value="">{label}</option>
      {Object.entries(choices).map(([key, text]) => <option key={key} value={key}>{text}</option>)}
    </select>
  </label>
}

function relative(timestamp) {
  const minutes = Math.max(0, Math.floor((Date.now() / 1000 - timestamp) / 60))
  if (minutes < 1) return 'Just now'
  if (minutes < 60) return minutes + 'm ago'
  if (minutes < 1440) return Math.floor(minutes / 60) + 'h ago'
  return Math.floor(minutes / 1440) + 'd ago'
}

function Job({ item, query, repositories }) {
  const diagnoses = new Set(item.outcomes.map(outcome => outcome.diagnosis).filter(Boolean))
  if (!diagnoses.size) diagnoses.add(item.completeness || item.state)
  const fixes = new Set(item.outcomes.map(outcome => outcome.fix).filter(status => status && status !== 'none'))
  const repo = repositories[item.repository_id] || item.repository
  return <article className="job grid">
    <div className="name"><a href={'/investigations/' + item.id + query} title={item.job}>{item.job || 'Job ' + item.job_id}</a>
      <small>#{item.run} <span>·</span> Attempt {item.attempt}</small>
    </div>
    <div className="repo" title={repo}>{repo}</div>
    <div className="branch"><span title={item.branch}><GitBranch size={14}/>{item.branch || 'Unknown branch'}</span>
      <Commit sha={item.sha}/></div>
    <div className="badges">{[...diagnoses].map(value => <Badge key={value} value={value}/>)}</div>
    <div className="badges">{fixes.size ? [...fixes].map(value => <Badge key={value} value={value}/>) : <Badge/>}</div>
    <time dateTime={new Date(item.updated * 1000).toISOString()}
      title={new Date(item.updated * 1000).toLocaleString()}>{relative(item.updated)}</time>
    <ChevronRight className="arrow" size={17}/>
  </article>
}

const metrics = [
  ['total', 'Matching jobs', Layers], ['confirmed', 'Cause confirmed', FileSearch],
  ['verified', 'Fix verified', ShieldCheck], ['failed', 'Fix failed', CircleX]
]
const statuses = ['Confirmed', 'Inconclusive', 'Blocked', 'Candidate', 'Verified', 'Unverified', 'Failed', 'Partial', 'Queued', 'Running']

const weekday = new Intl.DateTimeFormat(undefined, {weekday: 'short', timeZone: 'UTC'})
const calendarDate = new Intl.DateTimeFormat(undefined, {weekday: 'long', month: 'short', day: 'numeric', timeZone: 'UTC'})

function ActivityChart({ activity, selected, select }) {
  const max = Math.max(1, ...activity.map(({jobs}) => jobs))
  return <section className="activity" aria-label="Job updates over the last seven days">
    <div className="activityHeading">
      <h2>Jobs updated</h2><span>Last 7 days · UTC</span>
    </div>
    <div className="activityBars">
      {activity.map(({day, jobs}) => {
        const date = new Date(day + 'T00:00:00Z')
        const label = calendarDate.format(date) + ' · ' + jobs.toLocaleString() + (jobs === 1 ? ' job' : ' jobs')
        return <button key={day} className={'activityDay' + (jobs === 0 ? ' zero' : '')}
          type="button" aria-label={label} title={label} aria-pressed={selected === day}
          onClick={() => select(selected === day ? '' : day)}>
          <span className="activityTrack" aria-hidden="true">
            <span className="activityCount">{jobs.toLocaleString()}</span>
            <span className="activityBar" style={{height: 53 * jobs / max}}/>
          </span>
          <span aria-hidden="true">{weekday.format(date)}</span>
        </button>
      })}
    </div>
  </section>
}

function History({ data, refresh, loading, query, change }) {
  const params = new URLSearchParams(query)
  const [search, setSearch] = useState(params.get('q') || '')
  const page = Number(params.get('page')) || 1
  const day = params.get('day')
  const { total } = data.counts
  const pages = Math.max(1, Math.ceil(total / 10))
  const pastLastPage = total > 0 && page > pages
  function update(name, value, replace=false) {
    if (name === 'repository') params.delete('branch')
    if (name !== 'page') params.delete('page')
    if (!value || (name === 'page' && value === 1)) params.delete(name)
    else params.set(name, value)
    change(params, replace)
  }
  useEffect(() => {
    if ((params.get('q') || '') === search) return
    const handle = setTimeout(() => update('q', search, true), 300)
    return () => clearTimeout(handle)
  }, [search, query])
  useEffect(() => {
    const sync = () => setSearch(new URLSearchParams(location.search).get('q') || '')
    window.addEventListener('popstate', sync)
    return () => window.removeEventListener('popstate', sync)
  }, [])
  const filtered = ['q', 'repository', 'branch', 'status', 'day'].some(key => params.has(key))
  function reset() {
    setSearch('')
    change(new URLSearchParams())
  }
  return <>
    <div className="heading historyHeading">
      <div><h1>Investigations</h1><p>Failure history from GitHub Actions.</p></div>
      <button onClick={refresh} disabled={loading} className="button"><RefreshCw size={15} className={loading ? 'spin' : ''}/>Refresh</button>
    </div>
    <div className="overview">
      <section className="stats" aria-label="Investigation totals">
        {metrics.map(([key, label, Icon]) => <div key={key} className="stat">
          <strong>{data.counts[key].toLocaleString()}</strong>
          <span className={'statLabel ' + key}><Icon size={15}/>{label}</span>
        </div>)}
      </section>
      {data.activity && <ActivityChart activity={data.activity} selected={day} select={value => update('day', value)}/>}
    </div>
    <section className="panel listing" aria-busy={loading}>
      <div className="filters">
        <label className="search"><Search size={17}/>
          <input type="search" aria-label="Search investigations" placeholder="Search jobs, repos, branches, or commits" maxLength={128}
            value={search} onChange={event => setSearch(event.target.value)}/>
        </label>
        <Filter name="repository" icon={BookOpen} label="All repositories" choices={data.repositories}
          value={params.get('repository')} onChange={update}/>
        <Filter name="branch" icon={GitBranch} label="All branches" choices={Object.fromEntries(data.branches.map(value => [value, value]))}
          value={params.get('branch')} onChange={update}/>
        <Filter name="status" icon={ListFilter} label="All statuses" choices={Object.fromEntries(statuses.map(value => [value.toLowerCase(), value]))}
          value={params.get('status')} onChange={update}/>
        {filtered && <button className="clear" title="Clear filters" aria-label="Clear filters" onClick={reset}><X size={16}/></button>}
      </div>
      {day && <div className="dateFilter">
        <button className="clear" title="Clear date filter" aria-label={'Clear date filter for ' + day}
          onClick={() => update('day', '')}>{day} UTC<X size={13}/></button>
      </div>}
      <div className="grid labels"><span>Job</span><span>Repository</span><span>Branch / Commit</span>
        <span>Diagnosis</span><span>Fix</span><span>Updated</span></div>
      {data.items.map(item => <Job item={item} key={item.id} query={query} repositories={data.repositories}/>)}
      {!data.items.length && <div className="empty"><FileSearch size={32}/>
        {pastLastPage ? <>
          <h2>No jobs on this page</h2>
          <button className="link" onClick={() => update('page', pages)}>Go to page {pages} <ArrowRight size={15}/></button>
        </> : <>
          <h2>{filtered ? 'No matching investigations' : 'No investigations yet'}</h2>
          {filtered ? <button className="link" onClick={reset}>Show all investigations <ArrowRight size={15}/></button>
            : <p>Failed jobs from enrolled workflows will appear here.</p>}
        </>}
      </div>}
      <footer><span aria-live="polite">{data.items.length ? ((page-1)*10+1) + '–' + ((page-1)*10 + data.items.length) + ' of ' + total : '0 results'}</span>
        <div className="pager">
          <button className="button" disabled={page <= 1 || loading} onClick={() => update('page', page-1)} aria-label="Previous page"><ChevronLeft size={16}/></button>
          Page {page} of {pages}
          <button className="button" disabled={page >= pages || loading} onClick={() => update('page', page+1)} aria-label="Next page"><ChevronRight size={16}/></button>
        </div>
      </footer>
    </section>
  </>
}

function App() {
  const [query, setQuery] = useState(location.search)
  const [data, setData] = useState(null)
  const [error, setError] = useState('')
  const [loading, setLoading] = useState(false)
  const [request, setRequest] = useState(0)
  const refresh = () => setRequest(number => number + 1)
  const id = location.pathname.split('/')[2]
  function change(params, replace=false) {
    history[replace ? 'replaceState' : 'pushState']({}, '', params.size ? '/?' + params : '/')
    setQuery(location.search)
  }
  useEffect(() => {
    const sync = () => setQuery(location.search)
    window.addEventListener('popstate', sync)
    return () => window.removeEventListener('popstate', sync)
  }, [])
  useEffect(() => {
    const controller = new AbortController()
    setLoading(true)
    setError('')
    const params = new URLSearchParams(query)
    params.delete('size')
    const url = '/api/investigations' + (id ? '/' + id : '?' + params)
    fetch(url, {signal: controller.signal}).then(async response => {
      if (!response.ok) throw new Error(response.status === 404 ? 'Investigation unavailable' :
        response.status === 401 ? 'Sign in to view investigations' : 'Could not load investigations')
      const result = await response.json()
      if (!controller.signal.aborted) setData(result)
    }).catch(reason => {
      if (!controller.signal.aborted) setError(reason.message)
    }).finally(() => {
      if (!controller.signal.aborted) setLoading(false)
    })
    return () => controller.abort()
  }, [id, query, request])
  return <><Header viewer={data?.viewer} demo={data?.demo}/><main className="wrapper">
    {error ? <div className="empty panel"><AlertCircle/><h2>{error}</h2>
      <a className="link" href="/"><ArrowLeft size={15}/>All investigations</a>
      <button className="button" onClick={refresh}>Retry</button></div>
    : !data ? <div className="empty" role="status"><RefreshCw className="spin"/>Loading investigations…</div>
    : id ? <Detail job={data} query={query}/> : <History {...{data, query, loading, refresh, change}}/>}
  </main></>
}

createRoot(document.getElementById('root')).render(<App/>)

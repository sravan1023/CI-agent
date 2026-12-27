import React, { useState } from 'react'
import {
  Activity, AlertCircle, Check, CircleCheck, CircleDashed, CircleHelp, CircleX, Clock3,
  Copy, GitCommitHorizontal, GitPullRequest, ShieldCheck, SquareMinus
} from 'lucide-react'

const icons = {
  confirmed: CircleCheck, verified: ShieldCheck, failed: CircleX, blocked: SquareMinus,
  inconclusive: CircleHelp, unverified: AlertCircle, candidate: GitPullRequest,
  running: Activity, queued: Clock3, passed: CircleCheck, skipped: SquareMinus,
  partial: CircleDashed, done: Check
}

export function Badge({ value }) {
  const Icon = icons[value] || CircleDashed
  if (!value || value === 'none') return <span className="muted">—</span>
  return <span className={'badge ' + value}><Icon size={14}/>{value.replaceAll('_', ' ')}</span>
}

export function Commit({ sha }) {
  const [copied, setCopied] = useState(false)
  const [error, setError] = useState(false)
  if (!sha) return <span className="muted">Unavailable</span>
  async function copy() {
    try {
      await navigator.clipboard.writeText(sha)
      setCopied(true)
      setTimeout(() => setCopied(false), 1500)
    } catch {
      setError(true)
    }
  }
  return <button className="commit" onClick={copy} aria-label={copied ? 'Copied' : 'Copy commit ' + sha} title={sha}>
    <GitCommitHorizontal size={16}/>{error ? sha : sha.slice(0, 7)}
    {copied ? <Check size={13}/> : <Copy size={13} className="copy"/>}
  </button>
}

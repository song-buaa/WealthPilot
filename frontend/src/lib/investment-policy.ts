import { useEffect, useState } from 'react'

interface PolicyClause {
  text: string
}

export interface HistoricalAllocationSource {
  snapshot_id: string
  snapshot_sha256: string
  policy_bundle_sha256: string
}

export type PortfolioDecisionSource = { analysis_ref: string } | (HistoricalAllocationSource & { scenario: object })

export interface PolicyContext {
  mode: 'LEGACY' | 'POLICY_ACTIVE' | 'UNAVAILABLE'
  bundle_sha?: string
  targets?: { denominator?: string }
  synthetic?: boolean
  risk_diagnostic?: { status: string }
  obligations?: Record<string, PolicyClause>
  philosophy?: PolicyClause
}

/** Keep legacy editors unmounted until the backend explicitly reports legacy mode. */
export function useInvestmentPolicy(view: 'risk' | 'full' | 'philosophy') {
  const [context, setContext] = useState<PolicyContext | null>(null)
  useEffect(() => {
    const request = new AbortController()
    fetch('/api/discipline/policy-context?view=' + view, { signal: request.signal })
      .then(async response => {
        if (!response.ok) throw new Error('POLICY_CONTEXT_UNAVAILABLE')
        return response.json() as Promise<PolicyContext>
      })
      .then(value => { if (!request.signal.aborted) setContext(value) })
      .catch(() => { if (!request.signal.aborted) setContext({ mode: 'UNAVAILABLE' }) })
    return () => request.abort()
  }, [view])
  return context
}

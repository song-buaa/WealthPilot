import { useEffect, useState } from 'react'
import PortfolioTransition from './PortfolioTransition'
import PortfolioGovernanceCard from './PortfolioGovernanceCard'

interface FrozenView {
  snapshot_id: string
  snapshot_sha256: string
}

interface AllocationResponse {
  policy_allocation?: FrozenView & {
    status: string
    expires_at: string
    policy_reference: { bundle_sha256: string }
  }
  qualification?: FrozenView
}

const isFrozenView = (value: FrozenView | undefined): value is FrozenView =>
  Boolean(value && /^asset-view:v1:[1-9][0-9]{0,17}$/.test(value.snapshot_id)
    && /^[a-f0-9]{64}$/.test(value.snapshot_sha256))

export default function ActiveAllocation({ policySha, currentAssets }:
  { policySha: string; currentAssets: boolean }) {
  const [view, setView] = useState<FrozenView | null>(null)
  useEffect(() => {
    if (currentAssets) return
    const request = new AbortController()
    fetch('/api/allocation/snapshot', { signal: request.signal })
      .then(async response => {
        const body = await response.json() as AllocationResponse
        if (request.signal.aborted) return
        const diagnostic = body.policy_allocation
        if (response.ok && diagnostic?.status === 'QUALIFIED_MAJOR_CLASSES' &&
            diagnostic.policy_reference.bundle_sha256 === policySha &&
            Date.parse(diagnostic.expires_at) > Date.now() && isFrozenView(diagnostic)) {
          setView(diagnostic)
        } else if (response.status === 409 && isFrozenView(body.qualification)) {
          // The existing scenario endpoint still checks snapshot and policy on use.
          setView(body.qualification)
        }
      })
      .catch(() => {})
    return () => request.abort()
  }, [currentAssets, policySha])

  if (currentAssets) return <PortfolioTransition />
  return view ? <PortfolioTransition key={view.snapshot_sha256}
    source={{ snapshot_id: view.snapshot_id, snapshot_sha256: view.snapshot_sha256, policy_bundle_sha256: policySha }} />
    : <PortfolioGovernanceCard readHistoryOnly />
}

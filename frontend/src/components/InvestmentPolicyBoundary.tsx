import type { ReactNode } from 'react'
import { useInvestmentPolicy, type PolicyContext } from '@/lib/investment-policy'

export default function InvestmentPolicyBoundary({ children, view, renderActive }: {
  children: ReactNode
  view: 'full' | 'philosophy'
  renderActive: (context: PolicyContext) => ReactNode
}) {
  const context = useInvestmentPolicy(view)
  if (!context) return <p role="status">核对政策版本…</p>
  if (context.mode === 'LEGACY') return <>{children}</>
  if (context.mode === 'POLICY_ACTIVE') return <>{renderActive(context)}</>
  return <section role="alert">政策状态不可核验，不能回退旧规则或给出精确操作结论。</section>
}

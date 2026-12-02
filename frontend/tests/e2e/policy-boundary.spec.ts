/** Presentation-only fixtures. Backend policy qualification is tested separately. */
import { createServer, type Server } from 'node:http'
import { readFile } from 'node:fs/promises'
import { fileURLToPath } from 'node:url'
import { expect, test } from '@playwright/test'
let server: Server
let base: string
const dist = fileURLToPath(new URL('../../dist/', import.meta.url))
test.beforeAll(async () => {
  server=createServer(async (req,res) => {
    try {
      const path=(req.url ?? '/').split('?')[0]
      if(path.includes('..')) { res.writeHead(404).end();return }
      const file=path==='/' ? 'index.html' : path.slice(1)
      const data=await readFile(dist+file)
      res.setHeader('Content-Type',file.endsWith('.js')?'application/javascript':file.endsWith('.css')?'text/css':'text/html')
      res.end(data)
    } catch { res.writeHead(404).end() }
  })
  await new Promise<void>(resolve => server.listen(0,'127.0.0.1',resolve))
  const address=server.address()
  if(!address || typeof address==='string')throw new Error('TEST_SERVER_UNAVAILABLE')
  base=`http://127.0.0.1:${address.port}`
})
test.afterAll(() => server?.close())

for(const mode of ['LEGACY','POLICY_ACTIVE','UNAVAILABLE']) {
  test(`policy ${mode}: legacy editor exposure and zero writes`,async ({page}) => {
    let writes=0
    const legacyReads: string[]=[]
    await page.route('**/api/**',async route => {
      const path=new URL(route.request().url()).pathname
      if(route.request().method()!=='GET')writes++
      if(path.includes('policy-context')) {
        await route.fulfill({json:{mode,status:mode==='POLICY_ACTIVE'?'ACTIVE':'NOT_ACTIVE',synthetic:true,
          bundle_id:'SYNTHETIC_BROWSER',bundle_version:1,bundle_sha:'f'.repeat(64),
          source_hashes:{philosophy:'a'.repeat(64),policy:'b'.repeat(64)},
          risk_diagnostic:{status:'UNKNOWN',asset_issues:['SYNTHETIC_MISSING_DENOMINATOR']},
          targets:{neutral:{cash:'0',us_etf:'.25'},growth_total:'.65',stable_total:'.35',etf_internal:{AAA:'.2'},direct_equity:{SYN1:'.03'}},
          obligations:{'5.3':{text:'SYNTHETIC APPROVED RULE'}},philosophy:{text:'SYNTHETIC BROWSER PHILOSOPHY'}}});return
      }
      if(path.includes('/discipline/'))legacyReads.push(path)
      await route.fulfill({json:path.endsWith('/handbook')?{source:'synthetic',content:'SYNTHETIC LEGACY'}:path.endsWith('/summary')?null:path.endsWith('/alerts')?{items:[]}:{}})
    })
    await page.goto(base+'/#/discipline')
    if(mode==='LEGACY') {
      await expect(page.getByRole('button',{name:'编辑',exact:true})).toBeVisible()
      expect(legacyReads.length).toBeGreaterThan(0)
    } else {
      await expect(page.getByRole('button',{name:'编辑',exact:true})).toHaveCount(0)
      expect(legacyReads).toEqual([])
      if(mode==='POLICY_ACTIVE') {
        await expect(page.getByText('核心规则配置', {exact:false})).toBeVisible()
        await expect(page.getByText('SYNTHETIC APPROVED RULE')).toBeVisible()
        await expect(page.getByRole('status')).toContainText('风险状态未知')
        await expect(page.getByText('SYNTHETIC_BROWSER', {exact:true})).toHaveCount(0)
        await expect(page.getByRole('region',{name:'ACTIVE 分层配置'})).toHaveCount(0)
        await expect(page.getByRole('button',{name:'上传',exact:true})).toHaveCount(0)
        await page.getByRole('button',{name:'投资纪律手册'}).click()
        await expect(page.getByText('SYNTHETIC APPROVED RULE')).toHaveCount(0)
      } else await expect(page.getByRole('alert')).toContainText('政策状态不可核验')
    }
    expect(writes).toBe(0)
  })
}

test('D previews both paths from a frozen 409 baseline without other writes', async ({ page }) => {
  const writes: string[] = []
  await page.route('**/api/**', async route => {
    const path = new URL(route.request().url()).pathname
    if (route.request().method() !== 'GET') writes.push(path)
    if (path.includes('policy-context')) {
      await route.fulfill({ json: { mode: 'POLICY_ACTIVE', status: 'ACTIVE', bundle_sha: 'f'.repeat(64),
        targets: { neutral: {}, etf_internal: {}, direct_equity: {}, growth_total: '.7', stable_total: '.3' } } })
    } else if (path === '/api/allocation/snapshot') {
      await route.fulfill({ status: 409, json: { detail: 'POLICY_FULL_INVESTABLE_DENOMINATOR_UNVERIFIED',
        qualification: { snapshot_id: 'asset-view:v1:1', snapshot_sha256: 'a'.repeat(64), issues: [] } } })
    } else if (path === '/api/allocation/simulate-transition') {
      const body = route.request().postDataJSON()
      expect(body.snapshot_sha256).toBe('a'.repeat(64))
      expect(body.policy_bundle_sha256).toBe('f'.repeat(64))
      expect(Object.keys(body.paths)).toEqual(['A', 'B'])
      const stage = { label: 'S1', investment_assets_cny: null, liabilities_cny: '150',
        newly_breached_issuers: [], allocation: {}, concentration: {}, cash: {}, actions: [] }
      await route.fulfill({ json: { basis: 'ILLUSTRATIVE_ASSUMPTION', paths: {
        A: [stage], B: [{ ...stage, cash: { 'action:sale': {
          account: 'account_fixture', currency: 'USD', amount: '100', state: 'UNSETTLED' } } }],
      } } })
    } else await route.fulfill({ json: path.endsWith('/summary') ? null : {} })
  })
  await page.goto(base + '/#/discipline')
  await page.getByText('多阶段资产修复模拟', { exact: true }).click()
  await page.getByRole('button', { name: '载入可编辑的 A/B 示例' }).click()
  await page.getByRole('button', { name: '运行模拟' }).click()
  await expect(page.getByText('假设基准 · 研究结果')).toBeVisible()
  await expect(page.getByRole('heading', { name: '路径 A' })).toBeVisible()
  await expect(page.getByRole('heading', { name: '路径 B' })).toBeVisible()
  await expect(page.getByText(/action:sale.*UNSETTLED/)).toBeVisible()
  expect(writes).toEqual(['/api/allocation/simulate-transition'])
})

test('Current D passes its reference to E, which cancels or saves exactly one checked item', async ({ page }) => {
  let saved = 0
  let cancelled = 0
  let previews = 0
  const analysisRef = 'c'.repeat(64)
  const forbidden: string[] = []
  const baseGovernance = '/api/allocation/governance'
  const receipt = { request_id: 'test-once', preview_token: 't'.repeat(32), preview_fingerprint: 'a'.repeat(64),
    expires_at: '2026-11-27T12:00:00Z' }
  await page.route('**/api/**', async route => {
    const path = new URL(route.request().url()).pathname
    if (path.includes('policy-context')) {
      await route.fulfill({ json: { mode: 'POLICY_ACTIVE', status: 'ACTIVE', bundle_sha: 'f'.repeat(64),
        targets: { denominator: 'REGISTERED_NON_PENSION_ASSETS' } } })
    } else if (path === '/api/allocation/simulate-transition') {
      const body = route.request().postDataJSON()
      expect(Object.keys(body)).toEqual(['paths'])
      expect(Object.keys(body.paths)).toEqual(['A', 'B'])
      const stage = { label: 'S0', investment_assets_cny: '300', liabilities_cny: '100',
        newly_breached_issuers: [], allocation: {}, concentration: {}, cash: {}, actions: [] }
      await route.fulfill({ json: { basis: 'QUALIFIED_BASELINE_SCENARIO',
        analysis_ref: analysisRef, paths: { A: [stage], B: [stage] } } })
    } else if (path === '/api/allocation/snapshot' || path.includes('prepare')) {
      forbidden.push(path)
      await route.fulfill({ status: 503, json: {} })
    } else if (path === baseGovernance + '/risk-preview') {
      expect(route.request().postDataJSON()).toEqual({})
      await route.fulfill({ json: { qualification: { status: 'UNKNOWN' }, actual_risk_candidates: {} } })
    } else if (path === baseGovernance + '/preview') {
      const draft = route.request().postDataJSON()
      expect(draft).not.toHaveProperty('snapshot_id')
      expect(draft).not.toHaveProperty('snapshot_sha256')
      expect(draft).not.toHaveProperty('policy_bundle_sha256')
      expect(draft).not.toHaveProperty('scenario')
      if (++previews === 1) expect(draft).not.toHaveProperty('analysis_ref')
      else {
        expect(draft.analysis_ref).toBe(analysisRef)
        expect(draft.selected_path).toBe('A')
      }
      await route.fulfill({ json: { ...receipt, payload: {
        qualification: { status: 'UNKNOWN', issues: ['TEST_UNKNOWN'] }, request: { bundle_id: 'test' },
        policy_reference: { bundle_version: 3 }, simulation: null,
        items: ['keep', 'hold'].map(item_id => ({ proposal: { item_id, kind: 'CONDITIONAL_HOLD',
          reason: 'test reason', review_due_at: '2026-12-01T10:00:00Z', expires_at: '2026-12-02T10:00:00Z',
          revoke_when: 'changed evidence' }, disposition_state: 'AWAITING_CONFIRMATION', event_states: [] })),
      } } })
    } else if (path === baseGovernance + '/commit') {
      const body = route.request().postDataJSON()
      expect(body.preview_fingerprint).toBe(receipt.preview_fingerprint)
      if (body.confirmation === '取消') {
        cancelled++
        expect(body.selected_item_ids).toEqual([])
        await route.fulfill({ json: { saved: false, cancelled: true } })
      } else {
        saved++
        expect(body.selected_item_ids).toEqual(['hold'])
        expect(body.confirmed).toBe(true)
        await route.fulfill({ json: { saved: true } })
      }
    } else if (path === baseGovernance) {
      await route.fulfill({ json: { capabilities: ['read', 'preview', 'confirm'], records: saved ? [{ bundle_id: 'test', revision: 1, bundle_state: 'RECORDED' }] : [],
        followups: [], risk_events: [] } })
    } else await route.fulfill({ json: path.endsWith('/summary') ? null : {} })
  })
  await page.goto(base + '/#/discipline')
  await page.getByText('组合人工决策与复核', { exact: true }).click()
  await page.getByRole('button', { name: '读取正式风险候选' }).click()
  await expect(page.getByRole('status', { name: '' }).filter({ hasText: '资产资格 UNKNOWN' })).toBeVisible()
  await page.getByLabel('决策草案 JSON').fill('{"bundle_id":"test"}')
  await page.getByRole('button', { name: '预览组合决定' }).click()
  await expect(page.getByRole('button', { name: '保存这次组合决定（0 项）' })).toBeDisabled()
  await page.getByRole('button', { name: '取消预览' }).click()
  expect(cancelled).toBe(1)
  expect(saved).toBe(0)
  await page.getByText('多阶段资产修复模拟', { exact: true }).click()
  await page.getByRole('button', { name: '载入可编辑的 A/B 示例' }).click()
  await page.getByRole('button', { name: '运行模拟' }).click()
  await expect(page.getByRole('heading', { name: '路径 B' })).toBeVisible()
  await page.getByRole('button', { name: '载入可编辑草案' }).click()
  await page.getByRole('button', { name: '预览组合决定' }).click()
  await page.getByRole('checkbox', { name: /hold/ }).check()
  await page.getByRole('button', { name: '保存这次组合决定（1 项）' }).click()
  await expect(page.getByText('已保存并读回确认版本。')).toBeVisible()
  expect(saved).toBe(1)
  expect(forbidden).toEqual([])
})

for (const currentAssets of [false, true]) {
  test(`F ${currentAssets ? 'current' : 'historical'} review keeps observation distinct from execution proof`, async ({ page }) => {
    const followups = '/api/allocation/governance'
    let reviews = 0
    const writes: string[] = []
    await page.route('**/api/**', async route => {
      const path = new URL(route.request().url()).pathname
      if (route.request().method() !== 'GET') writes.push(path)
      if (path.includes('policy-context')) {
        await route.fulfill({ json: { mode: 'POLICY_ACTIVE', status: 'ACTIVE', bundle_sha: 'f'.repeat(64),
          targets: currentAssets ? { denominator: 'REGISTERED_NON_PENSION_ASSETS' } : {} } })
      } else if (path === '/api/allocation/snapshot') {
        await route.fulfill({ status: 409, json: { detail: 'POLICY_FULL_INVESTABLE_DENOMINATOR_UNVERIFIED',
          qualification: { snapshot_id: 'asset-view:v1:2', snapshot_sha256: 'a'.repeat(64) } } })
      } else if (path === followups) {
        await route.fulfill({ json: { records: [], followups: [], risk_events: [] } })
      } else if (path === followups + '/reconcile') {
        expect(route.request().postDataJSON()).toEqual({ ...(currentAssets ? {} : {
          snapshot_id: 'asset-view:v1:2', snapshot_sha256: 'a'.repeat(64) }), bundle_id: null, order_links: {} })
        if (currentAssets && ++reviews === 1) {
          await route.fulfill({ json: { decision_state: 'NO_REVIEW_OBJECT' } })
          return
        }
        await route.fulfill({ json: { decision_revision_ref: 'plan:1', decision_state: 'REVIEW_REQUIRED',
          policy_changed: true, review_due_at: '2026-12-01T00:00:00Z',
          checkpoints: [{ item_id: 'S1', stage_label: 'S1', observation_status: 'CHECKPOINT_REACHED',
            actions: [{ action_id: 'PDD', observation_status: 'CHECKPOINT_REACHED',
              execution: { status: 'EVIDENCE_PENDING' }, target_amount_cny: '0', current: { current_amount_cny: '0' } }] }],
          next_review: 'REOPEN_E_PREVIEW_FOR_HUMAN_REVIEW',
        } })
      } else await route.fulfill({ json: path.endsWith('/summary') ? null : {} })
    })
    await page.goto(base + '/#/discipline')
    await page.getByText('组合人工决策与复核', { exact: true }).click()
    await page.getByRole('button', { name: '复核上次方案' }).click()
    if (currentAssets) {
      await expect(page.getByText('暂无可复核的组合决定。')).toBeVisible()
      await page.getByRole('button', { name: '复核上次方案' }).click()
    }
    const row = page.getByRole('row').filter({ hasText: 'PDD' })
    await expect(row).toContainText('CHECKPOINT_REACHED')
    await expect(row).toContainText('EVIDENCE_PENDING')
    await expect(page.getByText(/ACTIVE 政策已变化/)).toBeVisible()
    expect(writes).toEqual(Array(currentAssets ? 2 : 1).fill(followups + '/reconcile'))
  })
}

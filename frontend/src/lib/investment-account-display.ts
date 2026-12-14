import accountLabels from './investment-account-display.json'
import type { WealthItem } from '@/lib/api'

export function displayPlatform(platform: string): string {
  if (accountLabels.BINANCE_SPOT.aliases.includes(platform)) return accountLabels.BINANCE_SPOT.label
  return platform === '雪盈证券' ? '盈透证券' : platform
}

export function displayWealthItem(item: Pick<WealthItem, 'name' | 'kind' | 'item_type'>): string {
  if (item.kind !== 'asset' || item.item_type !== 'bank_cash') return item.name
  const label = item.name.trim().toLowerCase()
  const bank = [accountLabels.CMB_CHAOCHAOBAO, accountLabels.HSBC_ONE].find(
    entry => entry.aliases.some(alias => alias.toLowerCase() === label),
  )
  return bank?.label ?? item.name
}

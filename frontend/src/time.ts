// Display-only conversion of stored UTC timestamps ("YYYY-MM-DD HH:MM:SS") to California wall time.
// The IANA time zone database applies PST (UTC-8) and PDT (UTC-7) automatically, including DST changes.
const CALIFORNIA_ZONE = 'America/Los_Angeles'
const UTC_STAMP = /^(\d{4})-(\d{2})-(\d{2})[ T](\d{2}):(\d{2})(?::(\d{2}))?$/

export function californiaTime(value: unknown): string {
  if (value === null || value === undefined || value === '') return '—'
  const text = String(value).trim()
  const match = UTC_STAMP.exec(text)
  if (!match) return text
  const [, year, month, day, hour, minute, second = '00'] = match
  const instant = new Date(Date.UTC(Number(year), Number(month) - 1, Number(day), Number(hour), Number(minute), Number(second)))
  if (Number.isNaN(instant.getTime())) return text
  const parts = new Intl.DateTimeFormat('en-US', {
    timeZone: CALIFORNIA_ZONE,
    year: 'numeric',
    month: '2-digit',
    day: '2-digit',
    hour: '2-digit',
    minute: '2-digit',
    second: '2-digit',
    hourCycle: 'h23',
  }).formatToParts(instant)
  const pick = (type: string) => parts.find(part => part.type === type)?.value ?? ''
  return `${pick('year')}-${pick('month')}-${pick('day')} ${pick('hour')}:${pick('minute')}:${pick('second')}`
}

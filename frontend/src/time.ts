// create constant with instructions for the browser on how to
// display time

const ukTime = new Intl.DateTimeFormat('en-GB', {
  timeZone: 'Europe/London',
  weekday: 'short',
  hour: '2-digit',
  minute: '2-digit',
})

export function formatUk(iso: string): string {
  return ukTime.format(new Date(iso))
}

/** Tomorrow's date in the UK, as YYYY-MM-DD (the format a date input needs). */
export function ukTomorrow(now: Date = new Date()): string {
  // Swedish dates are written YYYY-MM-DD
  const today = new Intl.DateTimeFormat('sv-SE', { timeZone: 'Europe/London' }).format(now)
  const date = new Date(today) // midnight UTC, so adding a day ignores clock changes
  date.setUTCDate(date.getUTCDate() + 1)
  return date.toISOString().slice(0, 10)
}

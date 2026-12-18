// SPDX-License-Identifier: AGPL-3.0-only
import { pathToFileURL } from 'node:url'
export const unit = 10n ** 12n
export function charge(input, output, rates = [2n, 8n]) {
  if (![input, output].every(x => Number.isSafeInteger(x) && x >= 0) ||
      !Array.isArray(rates) || rates.length !== 2 ||
      !rates.every(x => typeof x === 'bigint' && x >= 0n)) throw Error('invalid usage or rate')
  return (BigInt(input)*rates[0] + BigInt(output)*rates[1]) * (unit / 1000000n)
}
export function settle(input, limit, actual, balance, rates) {
  const held = charge(input, limit, rates)
  const paid = charge(input, actual, rates)
  if (typeof balance !== 'bigint' || balance < held || actual > limit) throw Error('limit exceeded')
  return {held, paid, refund: held-paid, remaining: balance-paid}
}
export async function infer(request = fetch) {
  const res = await request('http://127.0.0.1:8080/v1/chat/completions', {
    method:'POST', redirect:'error', signal:AbortSignal.timeout(120000),
    headers:{'Content-Type':'application/json'},
    body:JSON.stringify({model:'local', messages:[{role:'user',content:'Explain GPU inference in one sentence.'}],max_tokens:128,stream:false})
  })
  if (!res.ok) throw Error('Inference HTTP '+res.status)
  const {usage,choices} = await res.json()
  if (!choices?.[0]?.message?.content || !usage || usage.completion_tokens > 128) throw Error('invalid response')
  return {text:choices[0].message.content, paid:charge(usage.prompt_tokens,usage.completion_tokens)}
}
if (process.argv[1] && import.meta.url === pathToFileURL(process.argv[1]).href) {
  const rates = [[1n,12n],[2n,8n]].sort((a,b)=>Number(charge(1000,500,a)-charge(1000,500,b)))[0]
  const result = process.argv.includes('--live') ? await infer() : settle(1000,500,250,unit,rates)
  console.log(JSON.stringify(result, (_,v)=>typeof v==='bigint' ? (v/unit)+'.'+String(v%unit).padStart(12,'0')+' CC' : v,2))
}

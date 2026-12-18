// SPDX-License-Identifier: AGPL-3.0-only
import test from 'node:test'
import assert from 'node:assert/strict'
import {charge,settle,infer,unit} from './demo.mjs'
test('conservation',()=>{
 const s=settle(1000,500,250,unit)
 assert.equal(s.held,6000000000n)
 assert.equal(s.paid,4000000000n)
 assert.equal(s.paid+s.refund,s.held)
 assert.equal(s.remaining+s.paid,unit)
})
test('limits',()=>{
 assert.throws(()=>settle(1,2,3,unit))
 assert.throws(()=>settle(1,2,1,0n))
 for(const x of [-1,0.1,undefined,NaN]) assert.throws(()=>charge(1,x))
})
test('HTTP adapter with fixture',async()=>{
 const r=await infer(async(url,opts)=>{
 assert.equal(new URL(url).pathname,'/v1/chat/completions')
 assert.equal(JSON.parse(opts.body).model,'local')
 return Response.json({choices:[{message:{content:'ok'}}],usage:{prompt_tokens:10,completion_tokens:5}})
 })
 assert.equal(r.paid,60000000n)
 await assert.rejects(infer(async()=>Response.json({})))
 await assert.rejects(infer(async()=>new Response(null,{status:500})))
})

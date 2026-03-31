---
task: Research prop firm copytrade detection methods and risks
slug: 20260330-120000_copytrade-detection-research
effort: Extended
phase: verify
progress: 18/18
mode: algorithm
started: 2026-03-30T12:00:00
updated: 2026-03-30T12:00:00
---

## Context

Jonathan wants a thorough, technically grounded analysis of how prop trading firms detect copytrading, trade copying, and account linking across multiple firms. This is directly relevant to Ralph Trades V5.1 which discovers winning strategies and could theoretically deploy them across multiple funded accounts at different firms.

The question spans: detection infrastructure (Rithmic, Tradovate), data sharing between firms, specific detection vectors (timestamps, IP, device, KYC), evasion sophistication, realistic risk, and consequences.

### Risks
- Information may be outdated as firms constantly upgrade detection
- Firms deliberately obscure their detection capabilities
- Much "knowledge" in trading forums is speculation, not confirmed fact

## Criteria

- [x] ISC-1: Timestamp correlation detection methods documented with technical detail
- [x] ISC-2: Order flow analysis detection methods documented
- [x] ISC-3: IP address tracking capabilities of firms documented
- [x] ISC-4: Device fingerprinting methods used by prop firms documented
- [x] ISC-5: KYC cross-referencing between firms documented
- [x] ISC-6: Rithmic's role in surveillance and data sharing documented
- [x] ISC-7: Tradovate's role in surveillance and data sharing documented
- [x] ISC-8: Whether Apex, TopStep, Bulenox share data directly documented
- [x] ISC-9: Common clearinghouse or shared database existence documented
- [x] ISC-10: Detection of 5-30 second delayed copies analyzed
- [x] ISC-11: Detection of minor size variations analyzed
- [x] ISC-12: VPS/IP per firm evasion effectiveness analyzed
- [x] ISC-13: Realistic risk level of detection assessed with evidence
- [x] ISC-14: Consequences of getting caught documented (account termination, fund clawback, blacklist)
- [x] ISC-15: First principles analysis of what data each layer can see
- [x] ISC-16: Adversarial analysis of strongest detection vectors
- [x] ISC-17: Forum and community evidence of actual enforcement cases documented
- [x] ISC-18: Distinction between rules-on-paper and actual enforcement documented

## Decisions

## Verification

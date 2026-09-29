# Persistence across recordings

Recordings: sun (9.0 h), mon (12.0 h), tue6h (6.0 h)

## REAL

| recording | all traded routes | not closable | closable | closable, one per book and pool | closable KuCoin | closable other exchanges |
|---|---|---|---|---|---|---|
| sun | 407 $608.77 | 43 $104.53 | 364 $504.24 | 208 $439.84 | 89 $174.37 | 275 $329.87 |
| mon | 617 $1,223.12 | 57 $913.49 | 560 $309.63 | 308 $279.08 | 141 $115.34 | 419 $194.29 |
| tue6h | 462 $373.84 | 81 $456.82 | 381 -$82.98 | 213 -$182.16 | 89 $122.94 | 292 -$205.92 |

| rule | mon | tue6h | total | selected route-days | days positive |
|---|---|---|---|---|---|
| prev_day | $417.11 (180) | $277.64 (328) | $694.75 | 508 | 2 of 2 |
| cumulative | $417.11 (180) | $309.39 (356) | $726.50 | 536 | 2 of 2 |
| cumulative2 | $0.00 (0) | $214.78 (188) | $214.78 | 188 | 1 of 2 |
| top20 | $155.86 (20) | $45.57 (20) | $201.42 | 40 | 2 of 2 |

| route | venue | sun | mon | tue6h | pooled closable | traded | positive |
|---|---|---|---|---|---|---|---|
| mexc:FETUSDT:ethereum | mexc | $103.70 | -$4.00 | $1.08 | $100.78 | 3 | 2 |
| mexc:WKCUSDT:bsc | mexc | x | $48.72 | $38.72 | $87.44 | 2 | 2 |
| gate:TEVA_USDT:base | gate | . | $86.81 | -$7.36 | $79.45 | 2 | 1 |
| mexc:NOCKUSDT:base | mexc | $70.49 | $5.06 | $0.03 | $75.57 | 3 | 3 |
| htx:btwusdt:bsc | htx | -$0.60 | $76.07 | -$2.72 | $72.75 | 3 | 1 |
| AIXBT|triangular|base:uniswap:0x7464850C|AIXBT-USDT+VIRTUA | kucoin | $17.12 | $36.91 | $10.44 | $64.46 | 3 | 3 |
| gate:POND_USDT:ethereum | gate | $22.59 | $5.66 | $33.11 | $61.36 | 3 | 3 |
| QI|triangular|avalanche:traderjoe:0x27745168|QI-USDT+AVAX- | kucoin | $42.32 | $14.96 | $3.40 | $60.68 | 3 | 3 |
| POND|two_point|ethereum:uniswap:0xd18748B9|POND-USDT | kucoin | $16.40 | $9.34 | $31.42 | $57.17 | 3 | 3 |
| QI|triangular|avalanche:pangolin:0xE530dC20|QI-USDT+AVAX-U | kucoin | $33.49 | $21.95 | $1.30 | $56.74 | 3 | 3 |
| bingx:BASECAT-USDT:base | bingx | $48.73 | $6.75 | $0.10 | $55.59 | 3 | 3 |
| mexc:SUEUSDT:bsc | mexc | -$0.16 | $53.13 | $0.80 | $53.77 | 3 | 2 |
| gate:WKC_USDT:bsc | gate | . | . | $43.06 | $43.06 | 1 | 1 |
| gate:XCX_USDT:bsc | gate | $16.07 | $20.27 | $0.36 | $36.70 | 3 | 3 |
| mexc:XENUSDT:ethereum | mexc | $0.12 | $35.37 | . | $35.49 | 2 | 2 |
| mexc:OLASUSDT:ethereum | mexc | $10.34 | $25.96 | -$1.24 | $35.06 | 3 | 2 |
| bybit:AGIUSDT:bsc | bybit | $14.61 | $18.66 | $1.63 | $34.90 | 3 | 3 |
| mexc:BZZUSDT:ethereum | mexc | . | $33.64 | . | $33.64 | 1 | 1 |
| gate:APU_USDT:ethereum | gate | . | $32.20 | . | $32.20 | 1 | 1 |
| mexc:GAMESTOPUSDT:ethereum | mexc | . | $26.57 | . | $26.57 | 1 | 1 |
| mexc:RIZEUSDT:base | mexc | $16.92 | . | $8.65 | $25.57 | 2 | 2 |
| mexc:RAILUSDT:ethereum | mexc | $0.66 | $24.08 | . | $24.74 | 2 | 2 |
| gate:BZZ_USDT:ethereum | gate | . | $24.73 | $0.01 | $24.74 | 2 | 2 |
| gate:FLIP_USDT:ethereum | gate | x | $24.42 | x | $24.42 | 1 | 1 |
| gate:PEIPEI_USDT:ethereum | gate | . | $24.02 | $0.27 | $24.29 | 2 | 2 |
| kucoin:RWA-USDT:base | kucoin | $16.79 | $4.84 | $2.24 | $23.86 | 3 | 3 |
| kucoin:LAPTOP-USDT:base | kucoin | $21.15 | $0.94 | . | $22.10 | 2 | 2 |
| kucoin:DSYNC-USDT:ethereum | kucoin | $0.34 | $1.22 | $20.31 | $21.87 | 3 | 3 |
| bybit:FLOCKUSDT:base | bybit | . | $20.60 | . | $20.60 | 1 | 1 |
| bingx:AUDIO-USDT:ethereum | bingx | $17.74 | $2.70 | -$0.12 | $20.32 | 3 | 2 |
| mexc:XCXUSDT:bsc | mexc | $12.48 | $7.63 | x | $20.11 | 2 | 2 |
| mexc:CREPE1USDT:bsc | mexc | $17.83 | $0.67 | $0.99 | $19.49 | 3 | 3 |
| gate:LAPTOP_USDT:base | gate | $17.27 | . | . | $17.27 | 1 | 1 |
| mexc:QUIDUSDT:base | mexc | $3.77 | $10.31 | $1.92 | $16.00 | 3 | 3 |
| COQ|triangular|avalanche:traderjoe:0x41aB86EE|COQ-USDT+AVA | kucoin | $6.59 | $1.14 | $7.98 | $15.71 | 3 | 3 |
| bybit:ESEUSDT:bsc | bybit | $14.34 | $0.53 | $0.75 | $15.62 | 3 | 3 |
| mexc:WILDUSDT:ethereum | mexc | $6.43 | $8.92 | -$0.20 | $15.16 | 3 | 2 |
| mexc:TATSUUSDT:ethereum | mexc | $12.51 | $2.33 | . | $14.84 | 2 | 2 |
| bybit:AVAILUSDT:ethereum | bybit | $14.03 | $0.65 | x | $14.68 | 2 | 2 |
| mexc:SOCKUSDT:bsc | mexc | $2.37 | $12.70 | -$0.55 | $14.51 | 3 | 2 |
| QNT|two_point|ethereum:uniswap:0xd57467b3|QNT-USDT | kucoin | . | -$45.77 | $3.12 | -$42.64 | 2 | 1 |
| htx:ampusdt:ethereum | htx | -$31.77 | -$13.70 | x | -$45.46 | 2 | 0 |
| htx:propyusdt:ethereum | htx | . | -$30.89 | -$14.65 | -$45.54 | 2 | 0 |
| mexc:QNTUSDT:ethereum | mexc | -$9.26 | -$41.03 | -$4.90 | -$55.19 | 3 | 0 |
| bybit:QNTUSDT:ethereum | bybit | -$10.91 | -$51.83 | -$4.56 | -$67.30 | 3 | 0 |
| QNT|triangular|ethereum:uniswap:0x24EE2c6B|QNT-USDT+ETH-US | kucoin | -$8.07 | -$60.69 | -$0.05 | -$68.81 | 3 | 0 |
| htx:boneusdt:ethereum | htx | $2.62 | -$77.46 | x | -$74.84 | 2 | 1 |
| htx:audiousdt:ethereum | htx | x | -$72.68 | -$3.44 | -$76.12 | 2 | 0 |
| htx:checkusdt:base | htx | -$2.22 | x | -$123.76 | -$125.98 | 2 | 0 |
| htx:gainusdt:bsc | htx | -$51.16 | -$144.51 | -$145.00 | -$340.66 | 3 | 0 |

## colo

| recording | all traded routes | not closable | closable | closable, one per book and pool | closable KuCoin | closable other exchanges |
|---|---|---|---|---|---|---|
| sun | 407 $716.87 | 43 $172.86 | 364 $544.01 | 208 $430.04 | 89 $169.65 | 275 $374.36 |
| mon | 617 $1,333.20 | 57 $945.78 | 560 $387.42 | 308 $351.66 | 141 $125.39 | 419 $262.03 |
| tue6h | 462 $590.97 | 81 $563.85 | 381 $27.12 | 213 -$73.29 | 89 $109.41 | 292 -$82.29 |

| rule | mon | tue6h | total | selected route-days | days positive |
|---|---|---|---|---|---|
| prev_day | $436.50 (186) | $277.97 (331) | $714.47 | 517 | 2 of 2 |
| cumulative | $436.50 (186) | $308.43 (366) | $744.93 | 552 | 2 of 2 |
| cumulative2 | $0.00 (0) | $205.18 (194) | $205.18 | 194 | 1 of 2 |
| top20 | $158.59 (20) | $51.99 (20) | $210.58 | 40 | 2 of 2 |

| route | venue | sun | mon | tue6h | pooled closable | traded | positive |
|---|---|---|---|---|---|---|---|
| mexc:FETUSDT:ethereum | mexc | $103.73 | -$3.98 | $1.08 | $100.83 | 3 | 2 |
| gate:TEVA_USDT:base | gate | . | $99.11 | -$7.11 | $92.00 | 2 | 1 |
| mexc:WKCUSDT:bsc | mexc | x | $51.08 | $40.77 | $91.85 | 2 | 2 |
| htx:btwusdt:bsc | htx | -$0.28 | $85.36 | -$2.12 | $82.95 | 3 | 1 |
| mexc:NOCKUSDT:base | mexc | $52.93 | $11.95 | $0.33 | $65.20 | 3 | 3 |
| AIXBT|triangular|base:uniswap:0x7464850C|AIXBT-USDT+VIRTUA | kucoin | $16.83 | $37.27 | $10.79 | $64.89 | 3 | 3 |
| gate:POND_USDT:ethereum | gate | $19.50 | $5.63 | $35.29 | $60.43 | 3 | 3 |
| QI|triangular|avalanche:pangolin:0xE530dC20|QI-USDT+AVAX-U | kucoin | $33.81 | $21.36 | $1.74 | $56.90 | 3 | 3 |
| QI|triangular|avalanche:traderjoe:0x27745168|QI-USDT+AVAX- | kucoin | $41.26 | $11.19 | $3.29 | $55.73 | 3 | 3 |
| bingx:BASECAT-USDT:base | bingx | $48.73 | $6.26 | $0.10 | $55.10 | 3 | 3 |
| POND|two_point|ethereum:uniswap:0xd18748B9|POND-USDT | kucoin | $15.74 | $11.42 | $21.50 | $48.66 | 3 | 3 |
| gate:WKC_USDT:bsc | gate | . | . | $41.81 | $41.81 | 1 | 1 |
| mexc:XENUSDT:ethereum | mexc | $0.14 | $39.53 | . | $39.68 | 2 | 2 |
| gate:XCX_USDT:bsc | gate | $17.13 | $20.28 | $0.38 | $37.79 | 3 | 3 |
| bybit:AGIUSDT:bsc | bybit | $18.44 | $17.01 | $1.68 | $37.12 | 3 | 3 |
| mexc:SUEUSDT:bsc | mexc | -$2.14 | $36.00 | $1.54 | $35.40 | 3 | 2 |
| mexc:OLASUSDT:ethereum | mexc | $10.24 | $26.38 | -$1.26 | $35.37 | 3 | 2 |
| mexc:BZZUSDT:ethereum | mexc | . | $33.24 | . | $33.24 | 1 | 1 |
| gate:APU_USDT:ethereum | gate | . | $32.20 | . | $32.20 | 1 | 1 |
| gate:PEIPEI_USDT:ethereum | gate | . | $27.81 | $1.74 | $29.55 | 2 | 2 |
| mexc:RIZEUSDT:base | mexc | $16.98 | . | $11.32 | $28.30 | 2 | 2 |
| mexc:GAMESTOPUSDT:ethereum | mexc | . | $26.80 | . | $26.80 | 1 | 1 |
| mexc:RAILUSDT:ethereum | mexc | $1.65 | $24.95 | . | $26.60 | 2 | 2 |
| gate:BZZ_USDT:ethereum | gate | . | $24.52 | $0.19 | $24.72 | 2 | 2 |
| kucoin:RWA-USDT:base | kucoin | $17.32 | $5.03 | $2.16 | $24.50 | 3 | 3 |
| gate:FLIP_USDT:ethereum | gate | x | $23.70 | x | $23.70 | 1 | 1 |
| mexc:XCXUSDT:bsc | mexc | $15.49 | $7.88 | x | $23.37 | 2 | 2 |
| COQ|triangular|avalanche:traderjoe:0x41aB86EE|COQ-USDT+AVA | kucoin | $6.85 | $6.38 | $8.61 | $21.84 | 3 | 3 |
| kucoin:LAPTOP-USDT:base | kucoin | $20.77 | $0.94 | . | $21.71 | 2 | 2 |
| mexc:NPCUSDT:ethereum | mexc | $1.38 | $15.13 | $4.20 | $20.71 | 3 | 3 |
| bybit:FLOCKUSDT:base | bybit | . | $20.55 | . | $20.55 | 1 | 1 |
| mexc:QUIDUSDT:base | mexc | $4.70 | $13.02 | $2.34 | $20.06 | 3 | 3 |
| bingx:AUDIO-USDT:ethereum | bingx | $14.73 | $3.08 | -$0.12 | $17.69 | 3 | 2 |
| mexc:CREPE1USDT:bsc | mexc | $15.17 | $1.32 | $0.99 | $17.48 | 3 | 3 |
| mexc:SOCKUSDT:bsc | mexc | $5.52 | $10.76 | $0.14 | $16.41 | 3 | 3 |
| mexc:WILDUSDT:ethereum | mexc | $5.73 | $10.45 | -$0.20 | $15.99 | 3 | 2 |
| mexc:TATSUUSDT:ethereum | mexc | $12.05 | $3.86 | . | $15.91 | 2 | 2 |
| mexc:RICEUSDT:bsc | mexc | $1.76 | $2.49 | $10.32 | $14.57 | 3 | 3 |
| bybit:ESEUSDT:bsc | bybit | $12.79 | $0.83 | $0.74 | $14.36 | 3 | 3 |
| mexc:QUSDT:bsc | mexc | $15.27 | $0.45 | -$1.54 | $14.19 | 3 | 2 |
| QNT|two_point|ethereum:uniswap:0xd57467b3|QNT-USDT | kucoin | . | -$43.50 | $3.67 | -$39.83 | 2 | 1 |
| htx:ampusdt:ethereum | htx | -$32.66 | -$13.61 | x | -$46.27 | 2 | 0 |
| htx:propyusdt:ethereum | htx | . | -$32.35 | -$14.65 | -$47.00 | 2 | 0 |
| mexc:QNTUSDT:ethereum | mexc | -$10.15 | -$37.70 | -$4.04 | -$51.89 | 3 | 0 |
| QNT|triangular|ethereum:uniswap:0x24EE2c6B|QNT-USDT+ETH-US | kucoin | -$9.83 | -$56.27 | $1.07 | -$65.02 | 3 | 1 |
| bybit:QNTUSDT:ethereum | bybit | -$10.05 | -$52.57 | -$3.57 | -$66.19 | 3 | 0 |
| htx:boneusdt:ethereum | htx | $1.63 | -$84.87 | x | -$83.24 | 2 | 1 |
| htx:audiousdt:ethereum | htx | x | -$80.19 | -$3.82 | -$84.01 | 2 | 0 |
| htx:checkusdt:base | htx | -$1.43 | x | -$95.93 | -$97.37 | 2 | 0 |
| htx:gainusdt:bsc | htx | -$52.11 | -$165.05 | -$106.42 | -$323.59 | 3 | 0 |

## hedge_slow

| recording | all traded routes | not closable | closable | closable, one per book and pool | closable KuCoin | closable other exchanges |
|---|---|---|---|---|---|---|
| sun | 407 $451.40 | 43 $3.73 | 364 $447.66 | 208 $404.85 | 89 $155.28 | 275 $292.38 |
| mon | 617 $1,166.29 | 57 $919.04 | 560 $247.25 | 308 $231.23 | 141 $135.13 | 419 $112.12 |
| tue6h | 462 $427.48 | 81 $499.19 | 381 -$71.72 | 213 -$168.72 | 89 $131.40 | 292 -$203.12 |

| rule | mon | tue6h | total | selected route-days | days positive |
|---|---|---|---|---|---|
| prev_day | $389.50 (173) | $266.54 (325) | $656.04 | 498 | 2 of 2 |
| cumulative | $389.50 (173) | $294.42 (340) | $683.92 | 513 | 2 of 2 |
| cumulative2 | $0.00 (0) | $212.89 (179) | $212.89 | 179 | 1 of 2 |
| top20 | $152.60 (20) | $40.34 (20) | $192.94 | 40 | 2 of 2 |

| route | venue | sun | mon | tue6h | pooled closable | traded | positive |
|---|---|---|---|---|---|---|---|
| mexc:FETUSDT:ethereum | mexc | $103.78 | -$3.90 | $1.08 | $100.97 | 3 | 2 |
| mexc:WKCUSDT:bsc | mexc | x | $52.24 | $38.98 | $91.22 | 2 | 2 |
| mexc:NOCKUSDT:base | mexc | $74.91 | $2.93 | $0.01 | $77.85 | 3 | 3 |
| gate:TEVA_USDT:base | gate | . | $79.01 | -$15.23 | $63.78 | 2 | 1 |
| AIXBT|triangular|base:uniswap:0x7464850C|AIXBT-USDT+VIRTUA | kucoin | $16.10 | $37.23 | $10.33 | $63.66 | 3 | 3 |
| POND|two_point|ethereum:uniswap:0xd18748B9|POND-USDT | kucoin | $12.97 | $10.50 | $36.52 | $59.99 | 3 | 3 |
| QI|triangular|avalanche:traderjoe:0x27745168|QI-USDT+AVAX- | kucoin | $40.71 | $14.20 | $3.56 | $58.47 | 3 | 3 |
| htx:btwusdt:bsc | htx | -$1.28 | $61.90 | -$2.72 | $57.90 | 3 | 1 |
| bingx:BASECAT-USDT:base | bingx | $48.73 | $6.74 | $0.10 | $55.57 | 3 | 3 |
| QI|triangular|avalanche:pangolin:0xE530dC20|QI-USDT+AVAX-U | kucoin | $27.95 | $22.53 | $1.54 | $52.01 | 3 | 3 |
| gate:POND_USDT:ethereum | gate | $22.00 | $5.95 | $22.58 | $50.52 | 3 | 3 |
| gate:WKC_USDT:bsc | gate | . | . | $43.06 | $43.06 | 1 | 1 |
| bybit:AGIUSDT:bsc | bybit | $17.38 | $19.18 | $1.62 | $38.18 | 3 | 3 |
| gate:XCX_USDT:bsc | gate | $15.36 | $19.33 | $0.36 | $35.05 | 3 | 3 |
| mexc:XENUSDT:ethereum | mexc | $0.16 | $34.51 | . | $34.67 | 2 | 2 |
| kucoin:DSYNC-USDT:ethereum | kucoin | $0.34 | $1.90 | $32.11 | $34.35 | 3 | 3 |
| mexc:OLASUSDT:ethereum | mexc | $5.59 | $25.64 | -$1.21 | $30.02 | 3 | 2 |
| gate:APU_USDT:ethereum | gate | . | $29.11 | . | $29.11 | 1 | 1 |
| gate:PEIPEI_USDT:ethereum | gate | . | $27.10 | $0.27 | $27.37 | 2 | 2 |
| mexc:GAMESTOPUSDT:ethereum | mexc | . | $26.54 | . | $26.54 | 1 | 1 |
| mexc:BZZUSDT:ethereum | mexc | . | $26.02 | . | $26.02 | 1 | 1 |
| mexc:RAILUSDT:ethereum | mexc | $0.66 | $24.14 | . | $24.80 | 2 | 2 |
| gate:BZZ_USDT:ethereum | gate | . | $24.61 | $0.05 | $24.66 | 2 | 2 |
| gate:FLIP_USDT:ethereum | gate | x | $24.60 | x | $24.60 | 1 | 1 |
| kucoin:RWA-USDT:base | kucoin | $17.28 | $3.04 | $2.21 | $22.53 | 3 | 3 |
| mexc:RIZEUSDT:base | mexc | $16.95 | . | $4.97 | $21.93 | 2 | 2 |
| COQ|triangular|avalanche:traderjoe:0x41aB86EE|COQ-USDT+AVA | kucoin | $7.09 | $4.30 | $10.37 | $21.76 | 3 | 3 |
| kucoin:LAPTOP-USDT:base | kucoin | $20.40 | $0.94 | . | $21.35 | 2 | 2 |
| mexc:CREPE1USDT:bsc | mexc | $18.27 | $0.93 | $1.00 | $20.19 | 3 | 3 |
| bybit:FLOCKUSDT:base | bybit | . | $19.75 | . | $19.75 | 1 | 1 |
| mexc:SUEUSDT:bsc | mexc | -$0.63 | $19.58 | $0.76 | $19.71 | 3 | 2 |
| bingx:AUDIO-USDT:ethereum | bingx | $16.79 | $1.73 | -$0.12 | $18.40 | 3 | 2 |
| mexc:XCXUSDT:bsc | mexc | $10.65 | $7.67 | x | $18.32 | 2 | 2 |
| gate:LAPTOP_USDT:base | gate | $17.59 | . | . | $17.59 | 1 | 1 |
| mexc:QUIDUSDT:base | mexc | $3.45 | $12.10 | $1.92 | $17.47 | 3 | 3 |
| mexc:NPCUSDT:ethereum | mexc | $1.62 | $11.08 | $3.33 | $16.03 | 3 | 3 |
| bybit:ESEUSDT:bsc | bybit | $14.16 | $0.55 | $0.74 | $15.45 | 3 | 3 |
| mexc:TATSUUSDT:ethereum | mexc | $12.70 | $2.40 | . | $15.10 | 2 | 2 |
| mexc:WILDUSDT:ethereum | mexc | $6.27 | $8.92 | -$0.20 | $14.99 | 3 | 2 |
| ETHFI|triangular|ethereum:uniswap:0x553f5e94|ETHFI-USDT+ET | kucoin | . | $2.57 | $11.46 | $14.03 | 2 | 2 |
| QNT|two_point|ethereum:uniswap:0xd57467b3|QNT-USDT | kucoin | . | -$37.31 | $2.46 | -$34.85 | 2 | 1 |
| htx:ampusdt:ethereum | htx | -$31.77 | -$13.67 | x | -$45.44 | 2 | 0 |
| htx:propyusdt:ethereum | htx | . | -$32.35 | -$14.64 | -$47.00 | 2 | 0 |
| mexc:QNTUSDT:ethereum | mexc | -$9.91 | -$46.94 | -$2.51 | -$59.35 | 3 | 0 |
| bybit:QNTUSDT:ethereum | bybit | -$10.29 | -$52.44 | -$2.91 | -$65.64 | 3 | 0 |
| QNT|triangular|ethereum:uniswap:0x24EE2c6B|QNT-USDT+ETH-US | kucoin | -$10.60 | -$56.70 | -$1.19 | -$68.49 | 3 | 0 |
| htx:audiousdt:ethereum | htx | x | -$73.93 | -$2.97 | -$76.90 | 2 | 0 |
| htx:boneusdt:ethereum | htx | $2.51 | -$80.85 | x | -$78.34 | 2 | 1 |
| htx:checkusdt:base | htx | -$2.20 | x | -$120.16 | -$122.35 | 2 | 0 |
| htx:gainusdt:bsc | htx | -$51.18 | -$159.41 | -$119.37 | -$329.96 | 3 | 0 |

## lat_3

| recording | all traded routes | not closable | closable | closable, one per book and pool | closable KuCoin | closable other exchanges |
|---|---|---|---|---|---|---|
| sun | 407 $383.78 | 43 $57.38 | 364 $326.40 | 208 $322.98 | 89 $145.43 | 275 $180.96 |
| mon | 617 $952.55 | 57 $977.97 | 560 -$25.42 | 308 -$10.27 | 141 $65.48 | 419 -$90.90 |
| tue6h | 462 $323.11 | 81 $481.11 | 381 -$158.00 | 213 -$243.84 | 89 $114.45 | 292 -$272.45 |

| rule | mon | tue6h | total | selected route-days | days positive |
|---|---|---|---|---|---|
| prev_day | $312.56 (169) | $248.56 (299) | $561.13 | 468 | 2 of 2 |
| cumulative | $312.56 (169) | $266.09 (320) | $578.66 | 489 | 2 of 2 |
| cumulative2 | $0.00 (0) | $201.19 (173) | $201.19 | 173 | 1 of 2 |
| top20 | $122.64 (20) | $26.41 (20) | $149.05 | 40 | 2 of 2 |

| route | venue | sun | mon | tue6h | pooled closable | traded | positive |
|---|---|---|---|---|---|---|---|
| mexc:FETUSDT:ethereum | mexc | $103.70 | -$4.00 | $0.73 | $100.43 | 3 | 2 |
| mexc:WKCUSDT:bsc | mexc | x | $49.96 | $38.36 | $88.32 | 2 | 2 |
| AIXBT|triangular|base:uniswap:0x7464850C|AIXBT-USDT+VIRTUA | kucoin | $16.05 | $36.36 | $9.93 | $62.34 | 3 | 3 |
| gate:POND_USDT:ethereum | gate | $22.17 | $5.59 | $33.31 | $61.07 | 3 | 3 |
| mexc:NOCKUSDT:base | mexc | $70.26 | -$6.15 | -$3.54 | $60.57 | 3 | 1 |
| POND|two_point|ethereum:uniswap:0xd18748B9|POND-USDT | kucoin | $14.63 | $11.98 | $32.20 | $58.80 | 3 | 3 |
| bingx:BASECAT-USDT:base | bingx | $48.74 | $6.81 | $0.10 | $55.65 | 3 | 3 |
| gate:TEVA_USDT:base | gate | . | $66.17 | -$14.33 | $51.84 | 2 | 1 |
| QI|triangular|avalanche:traderjoe:0x27745168|QI-USDT+AVAX- | kucoin | $33.80 | $12.17 | $3.30 | $49.27 | 3 | 3 |
| QI|triangular|avalanche:pangolin:0xE530dC20|QI-USDT+AVAX-U | kucoin | $28.28 | $16.28 | $1.18 | $45.74 | 3 | 3 |
| htx:btwusdt:bsc | htx | -$1.40 | $43.17 | -$3.95 | $37.82 | 3 | 1 |
| gate:WKC_USDT:bsc | gate | . | . | $37.35 | $37.35 | 1 | 1 |
| mexc:XENUSDT:ethereum | mexc | $0.12 | $35.37 | . | $35.49 | 2 | 2 |
| mexc:BZZUSDT:ethereum | mexc | . | $33.64 | . | $33.64 | 1 | 1 |
| gate:APU_USDT:ethereum | gate | . | $32.20 | . | $32.20 | 1 | 1 |
| bybit:AGIUSDT:bsc | bybit | $14.72 | $16.37 | $0.97 | $32.07 | 3 | 3 |
| gate:XCX_USDT:bsc | gate | $15.42 | $15.60 | $0.34 | $31.36 | 3 | 3 |
| mexc:OLASUSDT:ethereum | mexc | $5.44 | $26.05 | -$1.24 | $30.25 | 3 | 2 |
| mexc:GAMESTOPUSDT:ethereum | mexc | . | $26.57 | . | $26.57 | 1 | 1 |
| gate:BZZ_USDT:ethereum | gate | . | $24.73 | $0.01 | $24.74 | 2 | 2 |
| mexc:RAILUSDT:ethereum | mexc | $0.66 | $24.06 | . | $24.71 | 2 | 2 |
| kucoin:DSYNC-USDT:ethereum | kucoin | $0.34 | $1.22 | $22.90 | $24.46 | 3 | 3 |
| gate:FLIP_USDT:ethereum | gate | x | $24.42 | x | $24.42 | 1 | 1 |
| kucoin:RWA-USDT:base | kucoin | $18.40 | $2.96 | $2.24 | $23.61 | 3 | 3 |
| gate:PEIPEI_USDT:ethereum | gate | . | $23.82 | -$2.24 | $21.58 | 2 | 1 |
| bingx:AUDIO-USDT:ethereum | bingx | $16.31 | $2.70 | -$0.12 | $18.89 | 3 | 2 |
| kucoin:LAPTOP-USDT:base | kucoin | $16.95 | $0.94 | . | $17.89 | 2 | 2 |
| COQ|triangular|avalanche:traderjoe:0x41aB86EE|COQ-USDT+AVA | kucoin | $6.82 | $2.59 | $8.06 | $17.47 | 3 | 3 |
| bybit:FLOCKUSDT:base | bybit | . | $16.57 | . | $16.57 | 1 | 1 |
| bybit:ESEUSDT:bsc | bybit | $14.18 | $0.66 | $0.75 | $15.60 | 3 | 3 |
| mexc:CREPE1USDT:bsc | mexc | $15.01 | $0.38 | $0.04 | $15.44 | 3 | 3 |
| mexc:QUIDUSDT:base | mexc | $3.06 | $10.40 | $1.93 | $15.40 | 3 | 3 |
| mexc:WILDUSDT:ethereum | mexc | $6.43 | $8.92 | -$0.20 | $15.16 | 3 | 2 |
| mexc:TATSUUSDT:ethereum | mexc | $12.51 | $2.35 | . | $14.86 | 2 | 2 |
| mexc:NPCUSDT:ethereum | mexc | $1.34 | $13.54 | -$0.14 | $14.73 | 3 | 2 |
| ETHFI|triangular|ethereum:uniswap:0x553f5e94|ETHFI-USDT+ET | kucoin | . | $2.74 | $11.46 | $14.20 | 2 | 2 |
| gate:LAPTOP_USDT:base | gate | $14.01 | . | . | $14.01 | 1 | 1 |
| bybit:AVAILUSDT:ethereum | bybit | $13.10 | $0.65 | x | $13.75 | 2 | 2 |
| PAAL|triangular|ethereum:uniswap:0x2a6c340b|PAAL-USDT+ETH- | kucoin | $0.05 | $6.26 | $6.67 | $12.97 | 3 | 3 |
| mexc:RIZEUSDT:base | mexc | $15.94 | . | -$3.27 | $12.67 | 2 | 1 |
| htx:ampusdt:ethereum | htx | -$31.77 | -$13.34 | x | -$45.11 | 2 | 0 |
| htx:propyusdt:ethereum | htx | . | -$30.90 | -$14.65 | -$45.54 | 2 | 0 |
| gate:Q_USDT:bsc | gate | -$45.84 | $0.29 | -$0.83 | -$46.38 | 3 | 1 |
| mexc:QNTUSDT:ethereum | mexc | -$11.40 | -$42.14 | -$5.72 | -$59.26 | 3 | 0 |
| bybit:QNTUSDT:ethereum | bybit | -$12.51 | -$52.59 | -$4.53 | -$69.63 | 3 | 0 |
| QNT|triangular|ethereum:uniswap:0x24EE2c6B|QNT-USDT+ETH-US | kucoin | -$7.98 | -$60.70 | -$2.45 | -$71.13 | 3 | 0 |
| htx:audiousdt:ethereum | htx | x | -$70.80 | -$3.44 | -$74.24 | 2 | 0 |
| htx:boneusdt:ethereum | htx | $2.62 | -$99.55 | x | -$96.93 | 2 | 1 |
| htx:checkusdt:base | htx | -$1.87 | x | -$140.03 | -$141.90 | 2 | 0 |
| htx:gainusdt:bsc | htx | -$66.90 | -$151.39 | -$128.18 | -$346.47 | 3 | 0 |

## norot

| recording | all traded routes | not closable | closable | closable, one per book and pool | closable KuCoin | closable other exchanges |
|---|---|---|---|---|---|---|
| sun | 407 -$49.49 | 43 -$473.30 | 364 $423.81 | 208 $335.88 | 89 $171.94 | 275 $251.87 |
| mon | 617 $201.24 | 57 -$12.67 | 560 $213.91 | 308 $89.83 | 141 $122.98 | 419 $90.93 |
| tue6h | 462 $36.72 | 81 $88.96 | 381 -$52.24 | 213 -$158.64 | 89 $141.79 | 292 -$194.03 |

| rule | mon | tue6h | total | selected route-days | days positive |
|---|---|---|---|---|---|
| prev_day | $386.79 (181) | $292.52 (328) | $679.32 | 509 | 2 of 2 |
| cumulative | $386.79 (181) | $318.27 (357) | $705.07 | 538 | 2 of 2 |
| cumulative2 | $0.00 (0) | $217.28 (189) | $217.28 | 189 | 1 of 2 |
| top20 | $119.68 (20) | $92.51 (20) | $212.18 | 40 | 2 of 2 |

| route | venue | sun | mon | tue6h | pooled closable | traded | positive |
|---|---|---|---|---|---|---|---|
| POND|two_point|ethereum:uniswap:0xd18748B9|POND-USDT | kucoin | $20.42 | $9.34 | $49.62 | $79.38 | 3 | 3 |
| htx:btwusdt:bsc | htx | -$0.60 | $75.75 | -$2.72 | $72.43 | 3 | 1 |
| QI|triangular|avalanche:traderjoe:0x27745168|QI-USDT+AVAX- | kucoin | $43.96 | $20.28 | $4.46 | $68.70 | 3 | 3 |
| gate:POND_USDT:ethereum | gate | $25.64 | $5.66 | $33.79 | $65.09 | 3 | 3 |
| mexc:NOCKUSDT:base | mexc | $57.30 | $6.06 | $0.31 | $63.68 | 3 | 3 |
| QI|triangular|avalanche:pangolin:0xE530dC20|QI-USDT+AVAX-U | kucoin | $36.15 | $21.80 | $2.01 | $59.96 | 3 | 3 |
| bingx:BASECAT-USDT:base | bingx | $49.73 | $9.30 | $0.10 | $59.14 | 3 | 3 |
| mexc:SUEUSDT:bsc | mexc | -$0.16 | $51.66 | $0.80 | $52.30 | 3 | 2 |
| gate:TEVA_USDT:base | gate | . | $53.53 | -$7.36 | $46.17 | 2 | 1 |
| gate:WKC_USDT:bsc | gate | . | . | $44.06 | $44.06 | 1 | 1 |
| mexc:WKCUSDT:bsc | mexc | x | $3.34 | $38.73 | $42.07 | 2 | 2 |
| mexc:XENUSDT:ethereum | mexc | $0.12 | $36.45 | . | $36.57 | 2 | 2 |
| gate:XCX_USDT:bsc | gate | $14.40 | $20.27 | $0.36 | $35.02 | 3 | 3 |
| mexc:FETUSDT:ethereum | mexc | $36.68 | -$4.00 | $1.08 | $33.76 | 3 | 2 |
| mexc:BZZUSDT:ethereum | mexc | . | $33.68 | . | $33.68 | 1 | 1 |
| gate:APU_USDT:ethereum | gate | . | $33.49 | . | $33.49 | 1 | 1 |
| bybit:FLOCKUSDT:base | bybit | . | $27.86 | . | $27.86 | 1 | 1 |
| mexc:GAMESTOPUSDT:ethereum | mexc | . | $27.77 | . | $27.77 | 1 | 1 |
| mexc:RAILUSDT:ethereum | mexc | $0.66 | $26.28 | . | $26.94 | 2 | 2 |
| mexc:RIZEUSDT:base | mexc | $16.92 | . | $9.65 | $26.57 | 2 | 2 |
| AIXBT|triangular|base:uniswap:0x7464850C|AIXBT-USDT+VIRTUA | kucoin | $11.95 | $9.78 | $3.34 | $25.07 | 3 | 3 |
| COQ|triangular|avalanche:traderjoe:0x41aB86EE|COQ-USDT+AVA | kucoin | $5.80 | $9.16 | $10.01 | $24.97 | 3 | 3 |
| gate:BZZ_USDT:ethereum | gate | . | $24.92 | $0.01 | $24.92 | 2 | 2 |
| gate:FLIP_USDT:ethereum | gate | x | $23.24 | x | $23.24 | 1 | 1 |
| kucoin:LAPTOP-USDT:base | kucoin | $22.15 | $0.94 | . | $23.10 | 2 | 2 |
| kucoin:DSYNC-USDT:ethereum | kucoin | $0.34 | $1.37 | $20.31 | $22.02 | 3 | 3 |
| mexc:XCXUSDT:bsc | mexc | $13.48 | $7.63 | x | $21.11 | 2 | 2 |
| mexc:CREPE1USDT:bsc | mexc | $17.83 | $0.67 | $0.99 | $19.49 | 3 | 3 |
| gate:LAPTOP_USDT:base | gate | $18.27 | . | . | $18.27 | 1 | 1 |
| kucoin:RWA-USDT:base | kucoin | $9.99 | $5.70 | $2.24 | $17.92 | 3 | 3 |
| bybit:AGIUSDT:bsc | bybit | $8.01 | $8.15 | $1.63 | $17.80 | 3 | 3 |
| mexc:OLASUSDT:ethereum | mexc | $7.24 | $11.36 | -$1.24 | $17.35 | 3 | 2 |
| bingx:AUDIO-USDT:ethereum | bingx | $14.07 | $2.57 | -$0.12 | $16.52 | 3 | 2 |
| bybit:ESEUSDT:bsc | bybit | $14.80 | $0.53 | $0.75 | $16.08 | 3 | 3 |
| mexc:WILDUSDT:ethereum | mexc | $6.43 | $8.92 | -$0.20 | $15.16 | 3 | 2 |
| mexc:TATSUUSDT:ethereum | mexc | $12.47 | $2.33 | . | $14.80 | 2 | 2 |
| ETHFI|triangular|ethereum:uniswap:0x553f5e94|ETHFI-USDT+ET | kucoin | . | $3.05 | $11.69 | $14.75 | 2 | 2 |
| mexc:RICEUSDT:bsc | mexc | $1.78 | $3.65 | $9.21 | $14.63 | 3 | 3 |
| mexc:SOCKUSDT:bsc | mexc | $2.37 | $12.70 | -$0.55 | $14.51 | 3 | 2 |
| PAAL|triangular|ethereum:uniswap:0x2a6c340b|PAAL-USDT+ETH- | kucoin | $0.06 | $6.65 | $6.66 | $13.37 | 3 | 3 |
| QNT|two_point|ethereum:uniswap:0xd57467b3|QNT-USDT | kucoin | . | -$45.77 | $3.25 | -$42.52 | 2 | 1 |
| htx:ampusdt:ethereum | htx | -$31.77 | -$13.70 | x | -$45.46 | 2 | 0 |
| htx:propyusdt:ethereum | htx | . | -$30.89 | -$14.65 | -$45.54 | 2 | 0 |
| mexc:QNTUSDT:ethereum | mexc | -$9.26 | -$41.03 | -$4.90 | -$55.19 | 3 | 0 |
| bybit:QNTUSDT:ethereum | bybit | -$10.91 | -$51.83 | -$4.56 | -$67.30 | 3 | 0 |
| QNT|triangular|ethereum:uniswap:0x24EE2c6B|QNT-USDT+ETH-US | kucoin | -$8.07 | -$60.69 | $0.04 | -$68.72 | 3 | 1 |
| htx:boneusdt:ethereum | htx | $4.77 | -$77.46 | x | -$72.69 | 2 | 1 |
| htx:audiousdt:ethereum | htx | x | -$72.68 | -$3.44 | -$76.12 | 2 | 0 |
| htx:checkusdt:base | htx | -$2.22 | x | -$123.76 | -$125.98 | 2 | 0 |
| htx:gainusdt:bsc | htx | -$51.16 | -$144.51 | -$145.00 | -$340.66 | 3 | 0 |

## fee_half

| recording | all traded routes | not closable | closable | closable, one per book and pool | closable KuCoin | closable other exchanges |
|---|---|---|---|---|---|---|
| sun | 447 $864.41 | 43 $174.11 | 404 $690.31 | 227 $546.56 | 97 $252.70 | 307 $437.60 |
| mon | 662 $1,446.20 | 59 $963.55 | 603 $482.65 | 329 $428.97 | 156 $193.71 | 447 $288.93 |
| tue6h | 503 $489.93 | 84 $471.23 | 419 $18.70 | 226 -$129.57 | 99 $146.02 | 320 -$127.32 |

| rule | mon | tue6h | total | selected route-days | days positive |
|---|---|---|---|---|---|
| prev_day | $690.16 (245) | $379.96 (378) | $1,070.12 | 623 | 2 of 2 |
| cumulative | $690.16 (245) | $407.67 (427) | $1,097.83 | 672 | 2 of 2 |
| cumulative2 | $0.00 (0) | $298.01 (248) | $298.01 | 248 | 1 of 2 |
| top20 | $185.03 (20) | $97.57 (20) | $282.60 | 40 | 2 of 2 |

| route | venue | sun | mon | tue6h | pooled closable | traded | positive |
|---|---|---|---|---|---|---|---|
| mexc:FETUSDT:ethereum | mexc | $108.79 | -$3.64 | $1.30 | $106.45 | 3 | 2 |
| gate:TEVA_USDT:base | gate | . | $105.16 | -$7.77 | $97.40 | 2 | 1 |
| mexc:WKCUSDT:bsc | mexc | x | $51.44 | $39.42 | $90.85 | 2 | 2 |
| gate:POND_USDT:ethereum | gate | $32.00 | $10.73 | $39.49 | $82.22 | 3 | 3 |
| QI|triangular|avalanche:pangolin:0xE530dC20|QI-USDT+AVAX-U | kucoin | $46.53 | $29.02 | $4.86 | $80.41 | 3 | 3 |
| QI|triangular|avalanche:traderjoe:0x27745168|QI-USDT+AVAX- | kucoin | $52.62 | $21.67 | $5.63 | $79.92 | 3 | 3 |
| htx:btwusdt:bsc | htx | $0.39 | $79.76 | -$3.59 | $76.56 | 3 | 2 |
| mexc:NOCKUSDT:base | mexc | $70.35 | $5.16 | $0.86 | $76.37 | 3 | 3 |
| AIXBT|triangular|base:uniswap:0x7464850C|AIXBT-USDT+VIRTUA | kucoin | $21.72 | $40.54 | $11.65 | $73.90 | 3 | 3 |
| POND|two_point|ethereum:uniswap:0xd18748B9|POND-USDT | kucoin | $20.09 | $11.12 | $28.49 | $59.69 | 3 | 3 |
| mexc:SUEUSDT:bsc | mexc | $0.58 | $57.00 | $1.39 | $58.96 | 3 | 3 |
| bingx:BASECAT-USDT:base | bingx | $49.93 | $7.94 | $0.11 | $57.98 | 3 | 3 |
| gate:WKC_USDT:bsc | gate | . | . | $44.53 | $44.53 | 1 | 1 |
| bybit:AGIUSDT:bsc | bybit | $21.13 | $18.20 | $2.66 | $41.99 | 3 | 3 |
| gate:XCX_USDT:bsc | gate | $18.54 | $21.62 | $0.74 | $40.91 | 3 | 3 |
| mexc:OLASUSDT:ethereum | mexc | $11.66 | $28.51 | -$1.18 | $38.99 | 3 | 2 |
| mexc:XENUSDT:ethereum | mexc | $0.21 | $36.33 | . | $36.54 | 2 | 2 |
| mexc:BZZUSDT:ethereum | mexc | . | $34.16 | . | $34.16 | 1 | 1 |
| gate:APU_USDT:ethereum | gate | . | $31.26 | . | $31.26 | 1 | 1 |
| mexc:RAILUSDT:ethereum | mexc | $3.08 | $25.36 | . | $28.44 | 2 | 2 |
| mexc:DSYNCUSDT:ethereum | mexc | $0.74 | $1.07 | $25.36 | $27.17 | 3 | 3 |
| mexc:GAMESTOPUSDT:ethereum | mexc | . | $27.13 | . | $27.13 | 1 | 1 |
| bingx:AUDIO-USDT:ethereum | bingx | $23.06 | $4.05 | -$0.30 | $26.81 | 3 | 2 |
| gate:FLIP_USDT:ethereum | gate | x | $26.63 | x | $26.63 | 1 | 1 |
| gate:PEIPEI_USDT:ethereum | gate | . | $25.50 | $1.02 | $26.52 | 2 | 2 |
| gate:BZZ_USDT:ethereum | gate | . | $25.48 | $0.22 | $25.70 | 2 | 2 |
| mexc:RIZEUSDT:base | mexc | $17.07 | . | $8.42 | $25.49 | 2 | 2 |
| kucoin:RWA-USDT:base | kucoin | $17.16 | $4.82 | $3.36 | $25.34 | 3 | 3 |
| COQ|triangular|avalanche:traderjoe:0x41aB86EE|COQ-USDT+AVA | kucoin | $7.11 | $8.29 | $9.74 | $25.13 | 3 | 3 |
| kucoin:LAPTOP-USDT:base | kucoin | $21.48 | $0.85 | . | $22.33 | 2 | 2 |
| mexc:XCXUSDT:bsc | mexc | $13.03 | $7.98 | x | $21.01 | 2 | 2 |
| mexc:RICEUSDT:bsc | mexc | $5.10 | $4.70 | $11.04 | $20.83 | 3 | 3 |
| mexc:CREPE1USDT:bsc | mexc | $18.49 | $0.89 | $1.10 | $20.48 | 3 | 3 |
| HANA|two_point|bsc:pancakeswap:0xd21bc229|HANA-USDT | kucoin | $11.12 | -$0.22 | $9.57 | $20.48 | 3 | 2 |
| gate:LAPTOP_USDT:base | gate | $18.29 | . | . | $18.29 | 1 | 1 |
| bybit:FLOCKUSDT:base | bybit | . | $18.21 | . | $18.21 | 1 | 1 |
| mexc:QUIDUSDT:base | mexc | $5.49 | $10.04 | $2.64 | $18.17 | 3 | 3 |
| bybit:ESEUSDT:bsc | bybit | $16.42 | $0.80 | $0.92 | $18.14 | 3 | 3 |
| mexc:NPCUSDT:ethereum | mexc | $0.91 | $15.06 | $1.91 | $17.88 | 3 | 3 |
| mexc:TATSUUSDT:ethereum | mexc | $14.29 | $2.75 | . | $17.04 | 2 | 2 |
| htx:propyusdt:ethereum | htx | . | -$28.62 | -$14.91 | -$43.53 | 2 | 0 |
| htx:ampusdt:ethereum | htx | -$40.63 | -$14.29 | x | -$54.91 | 2 | 0 |
| bybit:QNTUSDT:ethereum | bybit | -$11.20 | -$49.50 | -$3.39 | -$64.09 | 3 | 0 |
| gate:QNT_USDT:ethereum | gate | -$11.35 | -$52.22 | -$0.80 | -$64.38 | 3 | 0 |
| QNT|triangular|ethereum:uniswap:0x24EE2c6B|QNT-USDT+ETH-US | kucoin | -$10.24 | -$57.40 | -$3.67 | -$71.30 | 3 | 0 |
| mexc:QNTUSDT:ethereum | mexc | -$13.59 | -$55.13 | -$3.12 | -$71.85 | 3 | 0 |
| htx:audiousdt:ethereum | htx | x | -$73.00 | -$3.67 | -$76.67 | 2 | 0 |
| htx:boneusdt:ethereum | htx | $3.41 | -$88.41 | x | -$85.00 | 2 | 1 |
| htx:checkusdt:base | htx | -$3.01 | x | -$98.66 | -$101.67 | 2 | 0 |
| htx:gainusdt:bsc | htx | -$66.16 | -$145.83 | -$152.35 | -$364.34 | 3 | 0 |

## inv_2000

| recording | all traded routes | not closable | closable | closable, one per book and pool | closable KuCoin | closable other exchanges |
|---|---|---|---|---|---|---|
| sun | 407 $975.17 | 43 $159.91 | 364 $815.26 | 208 $691.17 | 89 $283.95 | 275 $531.31 |
| mon | 617 $1,697.00 | 57 $1,349.18 | 560 $347.82 | 308 $292.78 | 141 $169.17 | 419 $178.65 |
| tue6h | 462 $466.88 | 81 $548.22 | 381 -$81.34 | 213 -$237.31 | 89 $154.55 | 292 -$235.89 |

| rule | mon | tue6h | total | selected route-days | days positive |
|---|---|---|---|---|---|
| prev_day | $473.23 (183) | $383.18 (334) | $856.41 | 517 | 2 of 2 |
| cumulative | $473.23 (183) | $415.64 (364) | $888.87 | 547 | 2 of 2 |
| cumulative2 | $0.00 (0) | $308.23 (193) | $308.23 | 193 | 1 of 2 |
| top20 | $181.46 (20) | $57.05 (20) | $238.51 | 40 | 2 of 2 |

| route | venue | sun | mon | tue6h | pooled closable | traded | positive |
|---|---|---|---|---|---|---|---|
| mexc:NOCKUSDT:base | mexc | $147.95 | $6.11 | $0.24 | $154.29 | 3 | 3 |
| mexc:FETUSDT:ethereum | mexc | $131.69 | -$4.00 | $1.08 | $128.78 | 3 | 2 |
| gate:TEVA_USDT:base | gate | . | $119.45 | -$7.36 | $112.10 | 2 | 1 |
| mexc:WKCUSDT:bsc | mexc | x | $56.13 | $42.59 | $98.73 | 2 | 2 |
| AIXBT|triangular|base:uniswap:0x7464850C|AIXBT-USDT+VIRTUA | kucoin | $21.66 | $50.68 | $14.01 | $86.35 | 3 | 3 |
| kucoin:RWA-USDT:base | kucoin | $75.95 | $7.51 | $2.24 | $85.70 | 3 | 3 |
| QI|triangular|avalanche:traderjoe:0x27745168|QI-USDT+AVAX- | kucoin | $46.90 | $25.27 | $4.34 | $76.51 | 3 | 3 |
| gate:APU_USDT:ethereum | gate | . | $70.50 | . | $70.50 | 1 | 1 |
| htx:btwusdt:bsc | htx | -$0.99 | $72.14 | -$2.72 | $68.42 | 3 | 1 |
| POND|two_point|ethereum:uniswap:0xd18748B9|POND-USDT | kucoin | $19.17 | $9.34 | $39.71 | $68.23 | 3 | 3 |
| QI|triangular|avalanche:pangolin:0xE530dC20|QI-USDT+AVAX-U | kucoin | $38.89 | $25.16 | $2.32 | $66.36 | 3 | 3 |
| gate:FLIP_USDT:ethereum | gate | x | $64.51 | x | $64.51 | 1 | 1 |
| gate:WKC_USDT:bsc | gate | . | . | $62.52 | $62.52 | 1 | 1 |
| gate:POND_USDT:ethereum | gate | $27.97 | $5.66 | $28.21 | $61.84 | 3 | 3 |
| bingx:BASECAT-USDT:base | bingx | $49.73 | $7.76 | $0.10 | $57.59 | 3 | 3 |
| mexc:SUEUSDT:bsc | mexc | -$0.16 | $53.34 | $0.80 | $53.98 | 3 | 2 |
| gate:PEIPEI_USDT:ethereum | gate | . | $51.42 | $0.27 | $51.69 | 2 | 2 |
| mexc:OLASUSDT:ethereum | mexc | $11.47 | $39.78 | -$1.24 | $50.01 | 3 | 2 |
| bybit:AGIUSDT:bsc | bybit | $19.91 | $23.98 | $1.63 | $45.52 | 3 | 3 |
| gate:XCX_USDT:bsc | gate | $17.26 | $20.27 | $0.36 | $37.89 | 3 | 3 |
| mexc:XENUSDT:ethereum | mexc | $0.12 | $36.45 | . | $36.57 | 2 | 2 |
| mexc:BZZUSDT:ethereum | mexc | . | $33.68 | . | $33.68 | 1 | 1 |
| mexc:DSYNCUSDT:ethereum | mexc | $0.48 | $2.05 | $30.51 | $33.04 | 3 | 3 |
| bybit:FLOCKUSDT:base | bybit | . | $29.09 | . | $29.09 | 1 | 1 |
| bingx:AUDIO-USDT:ethereum | bingx | $27.74 | $0.94 | -$0.12 | $28.57 | 3 | 2 |
| mexc:GAMESTOPUSDT:ethereum | mexc | . | $27.77 | . | $27.77 | 1 | 1 |
| mexc:RAILUSDT:ethereum | mexc | $0.66 | $26.62 | . | $27.28 | 2 | 2 |
| kucoin:LAPTOP-USDT:base | kucoin | $25.75 | $0.94 | . | $26.70 | 2 | 2 |
| Q|two_point|bsc:pancakeswap:0x8Bafe0bd|Q-USDT | kucoin | $26.41 | . | -$0.02 | $26.39 | 2 | 1 |
| mexc:NPCUSDT:ethereum | mexc | $1.27 | $25.26 | -$0.14 | $26.39 | 3 | 2 |
| COQ|triangular|avalanche:traderjoe:0x41aB86EE|COQ-USDT+AVA | kucoin | $7.20 | $9.53 | $8.92 | $25.66 | 3 | 3 |
| gate:BZZ_USDT:ethereum | gate | . | $25.44 | $0.01 | $25.44 | 2 | 2 |
| mexc:RIZEUSDT:base | mexc | $16.92 | . | $8.21 | $25.13 | 2 | 2 |
| kucoin:DSYNC-USDT:ethereum | kucoin | $0.34 | $2.27 | $20.31 | $22.92 | 3 | 3 |
| mexc:QUIDUSDT:base | mexc | $5.11 | $14.76 | $1.92 | $21.79 | 3 | 3 |
| gate:LAPTOP_USDT:base | gate | $21.17 | . | . | $21.17 | 1 | 1 |
| mexc:XCXUSDT:bsc | mexc | $13.48 | $7.63 | x | $21.11 | 2 | 2 |
| mexc:CREPE1USDT:bsc | mexc | $17.83 | $0.67 | $0.99 | $19.49 | 3 | 3 |
| bybit:ESEUSDT:bsc | bybit | $17.24 | $0.53 | $0.75 | $18.52 | 3 | 3 |
| bybit:AVAILUSDT:ethereum | bybit | $16.79 | $0.65 | x | $17.44 | 2 | 2 |
| QNT|two_point|ethereum:uniswap:0xd57467b3|QNT-USDT | kucoin | . | -$55.89 | $3.25 | -$52.65 | 2 | 1 |
| htx:nymusdt:ethereum | htx | x | -$66.48 | x | -$66.48 | 1 | 0 |
| mexc:QNTUSDT:ethereum | mexc | -$4.02 | -$57.28 | -$6.75 | -$68.05 | 3 | 0 |
| bybit:QNTUSDT:ethereum | bybit | -$13.15 | -$58.94 | -$5.31 | -$77.40 | 3 | 0 |
| htx:propyusdt:ethereum | htx | . | -$63.59 | -$14.65 | -$78.23 | 2 | 0 |
| QNT|triangular|ethereum:uniswap:0x24EE2c6B|QNT-USDT+ETH-US | kucoin | -$10.12 | -$68.48 | -$0.05 | -$78.64 | 3 | 0 |
| htx:checkusdt:base | htx | -$1.88 | x | -$123.76 | -$125.63 | 2 | 0 |
| htx:audiousdt:ethereum | htx | x | -$141.16 | -$3.44 | -$144.60 | 2 | 0 |
| htx:boneusdt:ethereum | htx | $4.77 | -$150.43 | x | -$145.66 | 2 | 1 |
| htx:gainusdt:bsc | htx | -$51.16 | -$144.51 | -$229.75 | -$425.41 | 3 | 0 |

## transfer_fast

| recording | all traded routes | not closable | closable | closable, one per book and pool | closable KuCoin | closable other exchanges |
|---|---|---|---|---|---|---|
| sun | 407 $880.68 | 43 $235.21 | 364 $645.48 | 208 $584.14 | 89 $242.38 | 275 $403.10 |
| mon | 617 $2,003.66 | 57 $1,571.28 | 560 $432.38 | 307 $414.86 | 141 $164.55 | 419 $267.83 |
| tue6h | 462 $576.38 | 81 $661.79 | 381 -$85.41 | 213 -$175.02 | 89 $125.59 | 292 -$211.00 |

| rule | mon | tue6h | total | selected route-days | days positive |
|---|---|---|---|---|---|
| prev_day | $471.68 (180) | $323.49 (328) | $795.17 | 508 | 2 of 2 |
| cumulative | $471.68 (180) | $348.52 (357) | $820.20 | 537 | 2 of 2 |
| cumulative2 | $0.00 (0) | $246.19 (189) | $246.19 | 189 | 1 of 2 |
| top20 | $194.13 (20) | $59.71 (20) | $253.83 | 40 | 2 of 2 |

| route | venue | sun | mon | tue6h | pooled closable | traded | positive |
|---|---|---|---|---|---|---|---|
| mexc:FETUSDT:ethereum | mexc | $188.71 | -$4.00 | $1.08 | $185.80 | 3 | 2 |
| AIXBT|triangular|base:uniswap:0x7464850C|AIXBT-USDT+VIRTUA | kucoin | $30.30 | $67.93 | $15.26 | $113.49 | 3 | 3 |
| mexc:WKCUSDT:bsc | mexc | x | $67.42 | $44.53 | $111.95 | 2 | 2 |
| htx:btwusdt:bsc | htx | -$0.60 | $88.77 | -$2.72 | $85.45 | 3 | 1 |
| kucoin:RWA-USDT:base | kucoin | $73.05 | $6.44 | $2.24 | $81.72 | 3 | 3 |
| gate:TEVA_USDT:base | gate | . | $86.96 | -$7.36 | $79.60 | 2 | 1 |
| QI|triangular|avalanche:traderjoe:0x27745168|QI-USDT+AVAX- | kucoin | $42.48 | $16.29 | $3.40 | $62.17 | 3 | 3 |
| QI|triangular|avalanche:pangolin:0xE530dC20|QI-USDT+AVAX-U | kucoin | $34.79 | $25.65 | $1.29 | $61.73 | 3 | 3 |
| bingx:BASECAT-USDT:base | bingx | $48.73 | $6.75 | $0.10 | $55.59 | 3 | 3 |
| mexc:SUEUSDT:bsc | mexc | -$0.16 | $53.22 | $0.80 | $53.86 | 3 | 2 |
| gate:POND_USDT:ethereum | gate | $24.56 | $5.66 | $22.87 | $53.10 | 3 | 3 |
| POND|two_point|ethereum:uniswap:0xd18748B9|POND-USDT | kucoin | $12.39 | $9.34 | $28.62 | $50.36 | 3 | 3 |
| mexc:NOCKUSDT:base | mexc | $39.47 | $6.75 | $0.03 | $46.25 | 3 | 3 |
| gate:WKC_USDT:bsc | gate | . | . | $43.25 | $43.25 | 1 | 1 |
| mexc:OLASUSDT:ethereum | mexc | $10.34 | $31.41 | -$1.24 | $40.50 | 3 | 2 |
| bybit:AGIUSDT:bsc | bybit | $17.44 | $21.08 | $1.63 | $40.15 | 3 | 3 |
| gate:XCX_USDT:bsc | gate | $16.26 | $20.27 | $0.36 | $36.89 | 3 | 3 |
| mexc:XENUSDT:ethereum | mexc | $0.12 | $35.34 | . | $35.46 | 2 | 2 |
| gate:PEIPEI_USDT:ethereum | gate | . | $34.44 | $0.27 | $34.71 | 2 | 2 |
| mexc:BZZUSDT:ethereum | mexc | . | $33.63 | . | $33.63 | 1 | 1 |
| gate:APU_USDT:ethereum | gate | . | $33.08 | . | $33.08 | 1 | 1 |
| mexc:GAMESTOPUSDT:ethereum | mexc | . | $26.51 | . | $26.51 | 1 | 1 |
| mexc:RIZEUSDT:base | mexc | $16.92 | . | $8.65 | $25.57 | 2 | 2 |
| gate:FLIP_USDT:ethereum | gate | x | $25.22 | x | $25.22 | 1 | 1 |
| mexc:RAILUSDT:ethereum | mexc | $0.66 | $24.06 | . | $24.72 | 2 | 2 |
| gate:BZZ_USDT:ethereum | gate | . | $24.39 | $0.01 | $24.39 | 2 | 2 |
| bybit:FLOCKUSDT:base | bybit | . | $23.78 | . | $23.78 | 1 | 1 |
| kucoin:LAPTOP-USDT:base | kucoin | $21.15 | $0.94 | . | $22.10 | 2 | 2 |
| kucoin:DSYNC-USDT:ethereum | kucoin | $0.34 | $1.19 | $20.31 | $21.84 | 3 | 3 |
| bingx:AUDIO-USDT:ethereum | bingx | $21.60 | -$0.80 | -$0.12 | $20.69 | 3 | 1 |
| mexc:XCXUSDT:bsc | mexc | $12.48 | $7.63 | x | $20.11 | 2 | 2 |
| COQ|triangular|avalanche:traderjoe:0x41aB86EE|COQ-USDT+AVA | kucoin | $7.21 | $4.31 | $8.23 | $19.76 | 3 | 3 |
| mexc:CREPE1USDT:bsc | mexc | $17.83 | $0.67 | $0.99 | $19.49 | 3 | 3 |
| gate:LAPTOP_USDT:base | gate | $17.27 | . | . | $17.27 | 1 | 1 |
| bybit:ESEUSDT:bsc | bybit | $15.56 | $0.53 | $0.75 | $16.84 | 3 | 3 |
| mexc:QUIDUSDT:base | mexc | $4.11 | $9.55 | $1.92 | $15.58 | 3 | 3 |
| mexc:NPCUSDT:ethereum | mexc | $1.25 | $14.25 | -$0.14 | $15.37 | 3 | 2 |
| mexc:TATSUUSDT:ethereum | mexc | $12.99 | $2.33 | . | $15.32 | 2 | 2 |
| mexc:WILDUSDT:ethereum | mexc | $6.43 | $8.92 | -$0.20 | $15.16 | 3 | 2 |
| bybit:AVAILUSDT:ethereum | bybit | $14.46 | $0.65 | x | $15.10 | 2 | 2 |
| QNT|two_point|ethereum:uniswap:0xd57467b3|QNT-USDT | kucoin | . | -$38.60 | $3.12 | -$35.48 | 2 | 1 |
| htx:ampusdt:ethereum | htx | -$31.77 | -$13.70 | x | -$45.46 | 2 | 0 |
| htx:propyusdt:ethereum | htx | . | -$30.89 | -$14.65 | -$45.54 | 2 | 0 |
| mexc:QNTUSDT:ethereum | mexc | -$9.26 | -$41.03 | -$4.90 | -$55.19 | 3 | 0 |
| bybit:QNTUSDT:ethereum | bybit | -$10.91 | -$51.83 | -$4.56 | -$67.30 | 3 | 0 |
| QNT|triangular|ethereum:uniswap:0x24EE2c6B|QNT-USDT+ETH-US | kucoin | -$8.07 | -$60.69 | -$0.03 | -$68.80 | 3 | 0 |
| htx:boneusdt:ethereum | htx | $2.55 | -$77.46 | x | -$74.91 | 2 | 1 |
| htx:audiousdt:ethereum | htx | x | -$72.68 | -$3.44 | -$76.12 | 2 | 0 |
| htx:checkusdt:base | htx | -$2.22 | x | -$123.76 | -$125.98 | 2 | 0 |
| htx:gainusdt:bsc | htx | -$51.16 | -$144.51 | -$145.00 | -$340.66 | 3 | 0 |

## rem_patient

| recording | all traded routes | not closable | closable | closable, one per book and pool | closable KuCoin | closable other exchanges |
|---|---|---|---|---|---|---|
| sun | 407 $363.93 | 43 -$115.22 | 364 $479.14 | 208 $444.34 | 89 $220.07 | 275 $259.07 |
| mon | 617 $707.50 | 57 $630.71 | 560 $76.78 | 308 -$42.60 | 141 $156.26 | 419 -$79.47 |
| tue6h | 462 $368.30 | 81 $451.52 | 381 -$83.22 | 213 -$147.72 | 89 $129.40 | 292 -$212.62 |

| rule | mon | tue6h | total | selected route-days | days positive |
|---|---|---|---|---|---|
| prev_day | $440.51 (188) | $313.86 (334) | $754.37 | 522 | 2 of 2 |
| cumulative | $440.51 (188) | $337.55 (363) | $778.06 | 551 | 2 of 2 |
| cumulative2 | $0.00 (0) | $231.10 (195) | $231.10 | 195 | 1 of 2 |
| top20 | $189.46 (20) | $55.01 (20) | $244.47 | 40 | 2 of 2 |

| route | venue | sun | mon | tue6h | pooled closable | traded | positive |
|---|---|---|---|---|---|---|---|
| mexc:FETUSDT:ethereum | mexc | $103.70 | -$4.51 | $1.08 | $100.27 | 3 | 2 |
| gate:TEVA_USDT:base | gate | . | $94.23 | $0.89 | $95.12 | 2 | 2 |
| mexc:WKCUSDT:bsc | mexc | x | $50.56 | $38.46 | $89.03 | 2 | 2 |
| gate:POND_USDT:ethereum | gate | $24.70 | $12.12 | $51.51 | $88.32 | 3 | 3 |
| QI|triangular|avalanche:traderjoe:0x27745168|QI-USDT+AVAX- | kucoin | $51.68 | $17.27 | $3.63 | $72.59 | 3 | 3 |
| POND|two_point|ethereum:uniswap:0xd18748B9|POND-USDT | kucoin | $23.53 | $11.41 | $29.74 | $64.68 | 3 | 3 |
| QI|triangular|avalanche:pangolin:0xE530dC20|QI-USDT+AVAX-U | kucoin | $43.43 | $19.75 | $1.37 | $64.54 | 3 | 3 |
| AIXBT|triangular|base:uniswap:0x7464850C|AIXBT-USDT+VIRTUA | kucoin | $17.12 | $36.92 | $10.44 | $64.47 | 3 | 3 |
| mexc:NOCKUSDT:base | mexc | $59.99 | $5.50 | -$4.10 | $61.40 | 3 | 2 |
| htx:btwusdt:bsc | htx | -$3.18 | $62.75 | -$0.51 | $59.05 | 3 | 1 |
| bingx:BASECAT-USDT:base | bingx | $48.73 | $7.06 | $0.10 | $55.89 | 3 | 3 |
| gate:WKC_USDT:bsc | gate | . | . | $43.06 | $43.06 | 1 | 1 |
| mexc:XENUSDT:ethereum | mexc | $0.39 | $42.06 | . | $42.45 | 2 | 2 |
| mexc:OLASUSDT:ethereum | mexc | $11.14 | $29.77 | -$0.82 | $40.09 | 3 | 2 |
| mexc:OVPPUSDT:base | mexc | $18.13 | $18.60 | $3.19 | $39.91 | 3 | 3 |
| mexc:SUEUSDT:bsc | mexc | $0.69 | $38.17 | $1.00 | $39.86 | 3 | 3 |
| kucoin:RWA-USDT:base | kucoin | $30.19 | $5.03 | $2.24 | $37.45 | 3 | 3 |
| gate:XCX_USDT:bsc | gate | $16.79 | $20.23 | $0.38 | $37.41 | 3 | 3 |
| mexc:BZZUSDT:ethereum | mexc | . | $34.78 | . | $34.78 | 1 | 1 |
| gate:APU_USDT:ethereum | gate | . | $32.24 | . | $32.24 | 1 | 1 |
| mexc:RIZEUSDT:base | mexc | $17.76 | . | $12.01 | $29.77 | 2 | 2 |
| mexc:GAMESTOPUSDT:ethereum | mexc | . | $28.90 | . | $28.90 | 1 | 1 |
| gate:PEIPEI_USDT:ethereum | gate | . | $25.62 | $1.58 | $27.20 | 2 | 2 |
| gate:BZZ_USDT:ethereum | gate | . | $25.84 | $1.11 | $26.95 | 2 | 2 |
| bingx:AUDIO-USDT:ethereum | bingx | $23.82 | $3.20 | -$0.12 | $26.90 | 3 | 2 |
| mexc:WILDUSDT:ethereum | mexc | $8.77 | $16.17 | -$0.35 | $24.59 | 3 | 2 |
| gate:FLIP_USDT:ethereum | gate | x | $24.42 | x | $24.42 | 1 | 1 |
| bybit:FLOCKUSDT:base | bybit | . | $23.34 | . | $23.34 | 1 | 1 |
| bybit:ESEUSDT:bsc | bybit | $21.22 | $0.59 | $0.75 | $22.56 | 3 | 3 |
| bybit:AGIUSDT:bsc | bybit | $1.51 | $19.13 | $1.63 | $22.27 | 3 | 3 |
| kucoin:LAPTOP-USDT:base | kucoin | $21.15 | $0.94 | . | $22.10 | 2 | 2 |
| COQ|triangular|avalanche:traderjoe:0x41aB86EE|COQ-USDT+AVA | kucoin | $6.60 | $9.27 | $4.75 | $20.63 | 3 | 3 |
| mexc:CREPE1USDT:bsc | mexc | $17.37 | $0.55 | $0.99 | $18.92 | 3 | 3 |
| mexc:RAILUSDT:ethereum | mexc | -$3.98 | $22.82 | . | $18.84 | 2 | 1 |
| DMTR|triangular|ethereum:uniswap:0xCf3F7d85|DMTR-USDT+ETH- | kucoin | $4.13 | $4.06 | $10.27 | $18.46 | 3 | 3 |
| mexc:NPCUSDT:ethereum | mexc | $1.68 | $13.76 | $2.58 | $18.03 | 3 | 3 |
| mexc:TATSUUSDT:ethereum | mexc | $12.87 | $4.35 | . | $17.23 | 2 | 2 |
| mexc:XCXUSDT:bsc | mexc | $9.13 | $7.62 | x | $16.75 | 2 | 2 |
| bybit:AVAILUSDT:ethereum | bybit | $15.59 | $0.68 | x | $16.28 | 2 | 2 |
| mexc:SOCKUSDT:bsc | mexc | $7.38 | $10.77 | -$2.37 | $15.79 | 3 | 2 |
| QNT|triangular|ethereum:uniswap:0x24EE2c6B|QNT-USDT+ETH-US | kucoin | -$6.43 | -$33.62 | -$4.47 | -$44.52 | 3 | 0 |
| htx:propyusdt:ethereum | htx | . | -$31.31 | -$13.92 | -$45.23 | 2 | 0 |
| htx:ampusdt:ethereum | htx | -$32.10 | -$14.28 | x | -$46.38 | 2 | 0 |
| bybit:QNTUSDT:ethereum | bybit | -$7.63 | -$32.96 | -$12.88 | -$53.48 | 3 | 0 |
| mexc:QNTUSDT:ethereum | mexc | -$14.27 | -$40.12 | -$1.67 | -$56.06 | 3 | 0 |
| mexc:QUSDT:bsc | mexc | -$91.72 | $0.45 | -$1.55 | -$92.82 | 3 | 1 |
| htx:boneusdt:ethereum | htx | $0.88 | -$122.65 | x | -$121.77 | 2 | 1 |
| htx:checkusdt:base | htx | -$2.16 | x | -$153.15 | -$155.31 | 2 | 0 |
| htx:audiousdt:ethereum | htx | x | -$231.74 | -$7.51 | -$239.25 | 2 | 0 |
| htx:gainusdt:bsc | htx | -$91.87 | -$314.26 | -$133.74 | -$539.87 | 3 | 0 |

## depth_inrange

| recording | all traded routes | not closable | closable | closable, one per book and pool | closable KuCoin | closable other exchanges |
|---|---|---|---|---|---|---|
| sun | 403 $439.21 | 43 -$42.51 | 360 $481.72 | 205 $427.88 | 89 $173.61 | 271 $308.11 |
| mon | 608 $928.25 | 52 $655.46 | 556 $272.79 | 306 $251.94 | 141 $101.78 | 415 $171.01 |
| tue6h | 458 $343.82 | 81 $375.91 | 377 -$32.09 | 210 -$130.42 | 88 $122.17 | 289 -$154.26 |

| rule | mon | tue6h | total | selected route-days | days positive |
|---|---|---|---|---|---|
| prev_day | $347.85 (177) | $269.41 (320) | $617.27 | 497 | 2 of 2 |
| cumulative | $347.85 (177) | $219.82 (350) | $567.67 | 527 | 2 of 2 |
| cumulative2 | $0.00 (0) | $208.89 (184) | $208.89 | 184 | 1 of 2 |
| top20 | $171.07 (20) | $45.21 (20) | $216.28 | 40 | 2 of 2 |

| route | venue | sun | mon | tue6h | pooled closable | traded | positive |
|---|---|---|---|---|---|---|---|
| mexc:FETUSDT:ethereum | mexc | $103.70 | -$4.00 | $1.08 | $100.78 | 3 | 2 |
| mexc:WKCUSDT:bsc | mexc | x | $48.72 | $38.72 | $87.44 | 2 | 2 |
| gate:TEVA_USDT:base | gate | . | $86.81 | -$7.36 | $79.45 | 2 | 1 |
| mexc:NOCKUSDT:base | mexc | $70.49 | $5.06 | $0.03 | $75.57 | 3 | 3 |
| htx:btwusdt:bsc | htx | -$0.60 | $76.07 | -$2.72 | $72.75 | 3 | 1 |
| AIXBT|triangular|base:uniswap:0x7464850C|AIXBT-USDT+VIRTUA | kucoin | $17.12 | $36.91 | $10.44 | $64.46 | 3 | 3 |
| gate:POND_USDT:ethereum | gate | $22.59 | $5.66 | $33.11 | $61.36 | 3 | 3 |
| QI|triangular|avalanche:traderjoe:0x27745168|QI-USDT+AVAX- | kucoin | $42.32 | $14.96 | $3.40 | $60.68 | 3 | 3 |
| POND|two_point|ethereum:uniswap:0xd18748B9|POND-USDT | kucoin | $16.40 | $9.34 | $31.42 | $57.17 | 3 | 3 |
| QI|triangular|avalanche:pangolin:0xE530dC20|QI-USDT+AVAX-U | kucoin | $33.49 | $21.95 | $1.30 | $56.74 | 3 | 3 |
| bingx:BASECAT-USDT:base | bingx | $48.73 | $6.75 | $0.10 | $55.59 | 3 | 3 |
| mexc:SUEUSDT:bsc | mexc | -$0.16 | $53.13 | $0.80 | $53.77 | 3 | 2 |
| gate:WKC_USDT:bsc | gate | . | . | $43.06 | $43.06 | 1 | 1 |
| mexc:XENUSDT:ethereum | mexc | $0.12 | $35.37 | . | $35.49 | 2 | 2 |
| mexc:OLASUSDT:ethereum | mexc | $10.34 | $25.96 | -$1.24 | $35.06 | 3 | 2 |
| bybit:AGIUSDT:bsc | bybit | $14.61 | $18.66 | $1.63 | $34.90 | 3 | 3 |
| mexc:BZZUSDT:ethereum | mexc | . | $33.64 | . | $33.64 | 1 | 1 |
| gate:APU_USDT:ethereum | gate | . | $32.20 | . | $32.20 | 1 | 1 |
| gate:XCX_USDT:bsc | gate | $12.59 | $17.69 | $0.32 | $30.59 | 3 | 3 |
| mexc:GAMESTOPUSDT:ethereum | mexc | . | $26.57 | . | $26.57 | 1 | 1 |
| mexc:RIZEUSDT:base | mexc | $16.92 | . | $8.65 | $25.57 | 2 | 2 |
| mexc:RAILUSDT:ethereum | mexc | $0.66 | $24.08 | . | $24.74 | 2 | 2 |
| gate:BZZ_USDT:ethereum | gate | . | $24.73 | $0.01 | $24.74 | 2 | 2 |
| gate:FLIP_USDT:ethereum | gate | x | $24.42 | x | $24.42 | 1 | 1 |
| gate:PEIPEI_USDT:ethereum | gate | . | $24.02 | $0.27 | $24.29 | 2 | 2 |
| kucoin:RWA-USDT:base | kucoin | $16.79 | $4.84 | $2.24 | $23.86 | 3 | 3 |
| kucoin:LAPTOP-USDT:base | kucoin | $21.15 | $0.94 | . | $22.10 | 2 | 2 |
| kucoin:DSYNC-USDT:ethereum | kucoin | $0.34 | $1.22 | $20.31 | $21.87 | 3 | 3 |
| bybit:FLOCKUSDT:base | bybit | . | $20.60 | . | $20.60 | 1 | 1 |
| bingx:AUDIO-USDT:ethereum | bingx | $17.74 | $2.70 | -$0.12 | $20.32 | 3 | 2 |
| mexc:CREPE1USDT:bsc | mexc | $17.83 | $0.67 | $0.99 | $19.49 | 3 | 3 |
| gate:LAPTOP_USDT:base | gate | $17.27 | . | . | $17.27 | 1 | 1 |
| mexc:XCXUSDT:bsc | mexc | $9.29 | $7.08 | x | $16.38 | 2 | 2 |
| mexc:QUIDUSDT:base | mexc | $3.77 | $10.31 | $1.92 | $16.00 | 3 | 3 |
| COQ|triangular|avalanche:traderjoe:0x41aB86EE|COQ-USDT+AVA | kucoin | $6.59 | $1.14 | $7.98 | $15.71 | 3 | 3 |
| mexc:WILDUSDT:ethereum | mexc | $6.43 | $8.92 | -$0.20 | $15.16 | 3 | 2 |
| mexc:TATSUUSDT:ethereum | mexc | $12.51 | $2.33 | . | $14.84 | 2 | 2 |
| bybit:AVAILUSDT:ethereum | bybit | $14.03 | $0.65 | x | $14.68 | 2 | 2 |
| mexc:SOCKUSDT:bsc | mexc | $2.37 | $12.70 | -$0.55 | $14.51 | 3 | 2 |
| ETHFI|triangular|ethereum:uniswap:0x553f5e94|ETHFI-USDT+ET | kucoin | . | $2.78 | $11.69 | $14.48 | 2 | 2 |
| QNT|two_point|ethereum:uniswap:0xd57467b3|QNT-USDT | kucoin | . | -$45.77 | $3.12 | -$42.64 | 2 | 1 |
| htx:propyusdt:ethereum | htx | . | -$29.64 | -$13.43 | -$43.07 | 2 | 0 |
| htx:ampusdt:ethereum | htx | -$31.77 | -$13.70 | x | -$45.46 | 2 | 0 |
| mexc:QNTUSDT:ethereum | mexc | -$9.26 | -$41.03 | -$4.90 | -$55.19 | 3 | 0 |
| bybit:QNTUSDT:ethereum | bybit | -$10.91 | -$51.83 | -$4.56 | -$67.30 | 3 | 0 |
| QNT|triangular|ethereum:uniswap:0x24EE2c6B|QNT-USDT+ETH-US | kucoin | -$8.07 | -$60.69 | -$0.05 | -$68.81 | 3 | 0 |
| htx:boneusdt:ethereum | htx | $2.62 | -$77.46 | x | -$74.84 | 2 | 1 |
| htx:checkusdt:base | htx | $0.10 | x | -$75.48 | -$75.38 | 2 | 1 |
| htx:audiousdt:ethereum | htx | x | -$72.68 | -$3.44 | -$76.12 | 2 | 0 |
| htx:gainusdt:bsc | htx | -$51.16 | -$144.51 | -$145.00 | -$340.66 | 3 | 0 |

## mev_worst

| recording | all traded routes | not closable | closable | closable, one per book and pool | closable KuCoin | closable other exchanges |
|---|---|---|---|---|---|---|
| sun | 407 -$840.58 | 43 -$313.79 | 364 -$526.79 | 208 -$273.27 | 89 -$99.60 | 275 -$427.19 |
| mon | 617 -$907.29 | 57 $633.29 | 560 -$1,540.58 | 308 -$1,009.51 | 141 -$344.82 | 419 -$1,195.76 |
| tue6h | 462 -$652.88 | 81 $237.45 | 381 -$890.33 | 213 -$679.59 | 89 -$119.24 | 292 -$771.09 |

| rule | mon | tue6h | total | selected route-days | days positive |
|---|---|---|---|---|---|
| prev_day | -$125.33 (46) | -$20.69 (61) | -$146.02 | 107 | 0 of 2 |
| cumulative | -$125.33 (46) | -$25.47 (75) | -$150.80 | 121 | 0 of 2 |
| cumulative2 | $0.00 (0) | -$7.96 (41) | -$7.96 | 41 | 0 of 2 |
| top20 | $7.10 (20) | -$26.08 (20) | -$18.98 | 40 | 1 of 2 |

| route | venue | sun | mon | tue6h | pooled closable | traded | positive |
|---|---|---|---|---|---|---|---|
| mexc:FETUSDT:ethereum | mexc | $76.21 | -$4.97 | -$1.58 | $69.66 | 3 | 1 |
| gate:TEVA_USDT:base | gate | . | $61.06 | -$10.51 | $50.55 | 2 | 1 |
| bingx:BASECAT-USDT:base | bingx | $42.66 | -$0.03 | -$0.01 | $42.62 | 3 | 1 |
| gate:WKC_USDT:bsc | gate | . | . | $38.26 | $38.26 | 1 | 1 |
| mexc:WKCUSDT:bsc | mexc | x | -$2.65 | $33.38 | $30.73 | 2 | 1 |
| gate:APU_USDT:ethereum | gate | . | $26.89 | . | $26.89 | 1 | 1 |
| mexc:XENUSDT:ethereum | mexc | -$0.65 | $26.86 | . | $26.21 | 2 | 1 |
| htx:btwusdt:bsc | htx | -$6.42 | $39.16 | -$8.33 | $24.42 | 3 | 1 |
| mexc:GAMESTOPUSDT:ethereum | mexc | . | $21.94 | . | $21.94 | 1 | 1 |
| gate:XCX_USDT:bsc | gate | $1.85 | $15.17 | -$0.18 | $16.84 | 3 | 2 |
| mexc:BZZUSDT:ethereum | mexc | . | $16.60 | . | $16.60 | 1 | 1 |
| mexc:RIZEUSDT:base | mexc | $14.13 | . | $2.46 | $16.59 | 2 | 2 |
| kucoin:LAPTOP-USDT:base | kucoin | $16.98 | -$0.41 | . | $16.57 | 2 | 1 |
| mexc:SUEUSDT:bsc | mexc | -$4.98 | $21.36 | -$1.24 | $15.14 | 3 | 1 |
| gate:BZZ_USDT:ethereum | gate | . | $14.23 | -$1.00 | $13.23 | 2 | 1 |
| gate:LAPTOP_USDT:base | gate | $13.14 | . | . | $13.14 | 1 | 1 |
| mexc:CREPE1USDT:bsc | mexc | $13.83 | -$1.62 | $0.17 | $12.38 | 3 | 2 |
| gate:FLIP_USDT:ethereum | gate | x | $11.37 | x | $11.37 | 1 | 1 |
| kucoin:DSYNC-USDT:ethereum | kucoin | -$1.16 | -$3.17 | $14.04 | $9.71 | 3 | 1 |
| kucoin:ANOME-USDT:bsc | kucoin | -$0.09 | $9.21 | x | $9.12 | 2 | 1 |
| 4STOCK|two_point|bsc:pancakeswap:0x2Fe13112|4STOCK-USDT | kucoin | -$0.01 | $9.01 | -$0.31 | $8.68 | 3 | 1 |
| mexc:WILDUSDT:ethereum | mexc | $1.28 | $7.27 | -$0.53 | $8.02 | 3 | 2 |
| mexc:RAILUSDT:ethereum | mexc | -$3.57 | $11.53 | . | $7.97 | 2 | 1 |
| mexc:XCXUSDT:bsc | mexc | $1.82 | $5.81 | x | $7.63 | 2 | 2 |
| bingx:GTAI-USDT:bsc | bingx | . | $7.56 | x | $7.56 | 1 | 1 |
| TRAC|triangular|ethereum:uniswap:0xb1914469|TRAC-USDT+ETH- | kucoin | -$0.22 | . | $6.88 | $6.66 | 2 | 1 |
| mexc:AGRSUSDT:ethereum | mexc | $1.02 | $5.53 | . | $6.55 | 2 | 2 |
| gate:PEIPEI_USDT:ethereum | gate | . | $10.34 | -$3.86 | $6.48 | 2 | 1 |
| mexc:SOCKUSDT:bsc | mexc | -$1.97 | $8.99 | -$0.87 | $6.15 | 3 | 1 |
| bybit:ESEUSDT:bsc | bybit | $7.27 | -$0.83 | -$0.33 | $6.12 | 3 | 1 |
| mexc:TRACUSDT:ethereum | mexc | . | . | $6.00 | $6.00 | 1 | 1 |
| okx:LINEA-USDT:ethereum | okx | $2.38 | $3.55 | . | $5.93 | 2 | 2 |
| bybit:LINEAUSDT:ethereum | bybit | $2.29 | $3.56 | . | $5.85 | 2 | 2 |
| bingx:LINEA-USDT:ethereum | bingx | $2.23 | $3.29 | . | $5.53 | 2 | 2 |
| mexc:TATSUUSDT:ethereum | mexc | $6.82 | -$1.33 | . | $5.49 | 2 | 1 |
| mexc:ESEUSDT:bsc | mexc | $5.78 | -$0.19 | -$0.19 | $5.41 | 3 | 1 |
| mexc:LINEAUSDT:ethereum | mexc | $2.29 | $3.10 | . | $5.38 | 2 | 2 |
| ETHFI|triangular|ethereum:uniswap:0x553f5e94|ETHFI-USDT+ET | kucoin | . | -$1.35 | $6.02 | $4.66 | 2 | 1 |
| kucoin:LINGO-USDT:base | kucoin | $1.19 | $3.45 | x | $4.65 | 2 | 2 |
| gate:CREO_USDT:bsc | gate | -$0.02 | -$0.02 | $4.24 | $4.20 | 3 | 1 |
| POND|two_point|ethereum:uniswap:0xd18748B9|POND-USDT | kucoin | -$11.80 | -$7.15 | -$41.36 | -$60.31 | 3 | 0 |
| gate:POND_USDT:ethereum | gate | -$8.00 | -$8.27 | -$58.60 | -$74.87 | 3 | 0 |
| htx:audiousdt:ethereum | htx | x | -$85.03 | -$5.53 | -$90.56 | 2 | 0 |
| QNT|two_point|ethereum:uniswap:0xd57467b3|QNT-USDT | kucoin | . | -$88.01 | -$6.36 | -$94.37 | 2 | 0 |
| htx:boneusdt:ethereum | htx | $0.25 | -$96.99 | x | -$96.74 | 2 | 1 |
| bybit:QNTUSDT:ethereum | bybit | -$18.21 | -$74.61 | -$15.84 | -$108.67 | 3 | 0 |
| QNT|triangular|ethereum:uniswap:0x24EE2c6B|QNT-USDT+ETH-US | kucoin | -$13.43 | -$90.99 | -$11.53 | -$115.95 | 3 | 0 |
| mexc:QNTUSDT:ethereum | mexc | -$28.79 | -$79.43 | -$15.78 | -$124.00 | 3 | 0 |
| htx:checkusdt:base | htx | -$8.96 | x | -$127.85 | -$136.81 | 2 | 0 |
| htx:gainusdt:bsc | htx | -$52.88 | -$151.87 | -$153.07 | -$357.82 | 3 | 0 |

## X_instant

| recording | all traded routes | not closable | closable | closable, one per book and pool | closable KuCoin | closable other exchanges |
|---|---|---|---|---|---|---|
| sun | 407 $5,352.66 | 43 $1,622.68 | 364 $3,729.97 | 208 $2,089.74 | 89 $913.50 | 275 $2,816.48 |
| mon | 617 $8,479.10 | 57 $1,760.36 | 560 $6,718.74 | 309 $4,017.97 | 141 $1,630.03 | 419 $5,088.71 |
| tue6h | 462 $3,721.75 | 81 $904.22 | 381 $2,817.53 | 213 $1,529.04 | 89 $870.92 | 292 $1,946.60 |

| rule | mon | tue6h | total | selected route-days | days positive |
|---|---|---|---|---|---|
| prev_day | $4,830.16 (364) | $2,469.29 (560) | $7,299.45 | 924 | 2 of 2 |
| cumulative | $4,830.16 (364) | $2,701.13 (620) | $7,531.29 | 984 | 2 of 2 |
| cumulative2 | $0.00 (0) | $1,932.88 (304) | $1,932.88 | 304 | 1 of 2 |
| top20 | $810.06 (20) | $516.27 (20) | $1,326.33 | 40 | 2 of 2 |

| route | venue | sun | mon | tue6h | pooled closable | traded | positive |
|---|---|---|---|---|---|---|---|
| mexc:QNTUSDT:ethereum | mexc | $63.06 | $277.82 | $91.49 | $432.37 | 3 | 3 |
| bybit:QNTUSDT:ethereum | bybit | $50.45 | $235.52 | $80.19 | $366.16 | 3 | 3 |
| QNT|triangular|ethereum:uniswap:0x24EE2c6B|QNT-USDT+ETH-US | kucoin | $36.09 | $226.21 | $68.52 | $330.82 | 3 | 3 |
| gate:Q_USDT:bsc | gate | $253.89 | $47.89 | $6.05 | $307.84 | 3 | 3 |
| QNT|two_point|ethereum:uniswap:0xd57467b3|QNT-USDT | kucoin | . | $199.29 | $68.78 | $268.06 | 2 | 2 |
| gate:QNT_USDT:ethereum | gate | $31.94 | $175.29 | $49.06 | $256.29 | 3 | 3 |
| gate:TEVA_USDT:base | gate | . | $213.54 | $11.73 | $225.27 | 2 | 2 |
| gate:POND_USDT:ethereum | gate | $60.76 | $12.91 | $150.62 | $224.29 | 3 | 3 |
| Q|two_point|bsc:pancakeswap:0x8Bafe0bd|Q-USDT | kucoin | $197.12 | . | $6.48 | $203.60 | 2 | 2 |
| POND|two_point|ethereum:uniswap:0xd18748B9|POND-USDT | kucoin | $45.77 | $14.31 | $126.53 | $186.61 | 3 | 3 |
| mexc:NOCKUSDT:base | mexc | $84.67 | $74.22 | $7.68 | $166.56 | 3 | 3 |
| mexc:QUSDT:bsc | mexc | $152.10 | $0.38 | $3.73 | $156.21 | 3 | 3 |
| QI|triangular|avalanche:pangolin:0xE530dC20|QI-USDT+AVAX-U | kucoin | $87.47 | $45.67 | $16.33 | $149.47 | 3 | 3 |
| bingx:QNT-USDT:ethereum | bingx | $20.21 | $117.15 | $5.81 | $143.17 | 3 | 3 |
| QI|triangular|avalanche:traderjoe:0x27745168|QI-USDT+AVAX- | kucoin | $93.08 | $39.68 | $10.06 | $142.82 | 3 | 3 |
| SPK|triangular|ethereum:uniswap:0x39f748f2|SPK-USDT+ETH-US | kucoin | . | $62.16 | $78.05 | $140.21 | 2 | 2 |
| htx:gainusdt:bsc | htx | $2.83 | $27.65 | $100.80 | $131.29 | 3 | 3 |
| htx:btwusdt:bsc | htx | $7.38 | $114.24 | $6.80 | $128.42 | 3 | 3 |
| mexc:MARSCOINUSDT:bsc | mexc | $5.04 | $92.34 | $19.61 | $116.99 | 3 | 3 |
| mexc:PONDUSDT:ethereum | mexc | $33.81 | $4.08 | $74.56 | $112.45 | 3 | 3 |
| mexc:SUEUSDT:bsc | mexc | $19.95 | $88.17 | $1.65 | $109.77 | 3 | 3 |
| mexc:WKCUSDT:bsc | mexc | x | $53.18 | $55.78 | $108.97 | 2 | 2 |
| mexc:FETUSDT:ethereum | mexc | $101.61 | $3.43 | $1.77 | $106.81 | 3 | 3 |
| mexc:BTWUSDT:bsc | mexc | $0.63 | $94.55 | $7.20 | $102.37 | 3 | 3 |
| gate:BTW_USDT:bsc | gate | $1.52 | $93.02 | $4.78 | $99.32 | 3 | 3 |
| MARSCOIN|two_point|bsc:pancakeswap:0x14ca9d55|MARSCOIN-USD | kucoin | $5.44 | $74.40 | $19.39 | $99.23 | 3 | 3 |
| bybit:AURORAUSDT:ethereum | bybit | $26.92 | $48.11 | $21.13 | $96.16 | 3 | 3 |
| bingx:AUDIO-USDT:ethereum | bingx | $89.28 | $5.12 | $0.83 | $95.24 | 3 | 3 |
| bybit:APEXUSDT:ethereum | bybit | $6.19 | $76.17 | $8.09 | $90.46 | 3 | 3 |
| SOON|triangular|bsc:pancakeswap:0x0b2EB433|SOON-USDT+BNB-U | kucoin | $28.67 | $33.98 | $26.60 | $89.26 | 3 | 3 |
| kucoin:RWA-USDT:base | kucoin | $64.72 | $6.35 | $15.59 | $86.66 | 3 | 3 |
| gate:AURORA_USDT:ethereum | gate | $22.48 | $36.65 | $23.05 | $82.18 | 3 | 3 |
| mexc:AURORAUSDT:ethereum | mexc | $27.33 | $36.70 | $17.20 | $81.23 | 3 | 3 |
| mexc:SOONUSDT:bsc | mexc | $26.20 | $28.76 | $25.37 | $80.32 | 3 | 3 |
| mexc:APEXUSDT:ethereum | mexc | $5.55 | $69.81 | $4.80 | $80.16 | 3 | 3 |
| mexc:PHAUSDT:ethereum | mexc | $24.53 | $34.89 | $20.47 | $79.90 | 3 | 3 |
| bybit:AGIUSDT:bsc | bybit | $56.46 | $18.50 | $3.90 | $78.86 | 3 | 3 |
| gate:AUDIO_USDT:ethereum | gate | $68.20 | $6.55 | $0.61 | $75.37 | 3 | 3 |
| gate:CESS_USDT:bsc | gate | $1.06 | $20.47 | $50.76 | $72.29 | 3 | 3 |
| bybit:FLOCKUSDT:base | bybit | . | $66.34 | . | $66.34 | 1 | 1 |
| mexc:PMTUSDT:bsc | mexc | x | $0.15 | . | $0.15 | 1 | 1 |
| gate:AZUR_USDT:ethereum | gate | . | $0.12 | x | $0.12 | 1 | 1 |
| mexc:PALUSDT:bsc | mexc | . | $0.11 | . | $0.11 | 1 | 1 |
| mexc:LAZIOUSDT:bsc | mexc | . | . | $0.11 | $0.11 | 1 | 1 |
| bingx:AGI-USDT:bsc | bingx | . | . | $0.11 | $0.11 | 1 | 1 |
| htx:magicusdt:arbitrum | htx | . | x | $0.11 | $0.11 | 1 | 1 |
| mexc:IMOUSDT:base | mexc | . | $0.11 | . | $0.11 | 1 | 1 |
| bingx:AIOZ-USDT:bsc | bingx | . | $0.11 | . | $0.11 | 1 | 1 |
| htx:carvusdt:base | htx | . | $0.10 | . | $0.10 | 1 | 1 |
| gate:MAVIA_USDT:base | gate | . | $0.10 | . | $0.10 | 1 | 1 |

## ENGINE_LIKE

| recording | all traded routes | not closable | closable | closable, one per book and pool | closable KuCoin | closable other exchanges |
|---|---|---|---|---|---|---|
| sun | 362 $3,836.77 | 43 $1,349.61 | 319 $2,487.16 | 186 $1,472.75 | 74 $544.01 | 245 $1,943.15 |
| mon | 562 $6,690.31 | 57 $1,692.98 | 505 $4,997.33 | 276 $2,941.42 | 123 $1,218.12 | 382 $3,779.22 |
| tue6h | 418 $2,928.40 | 80 $710.37 | 338 $2,218.03 | 187 $1,108.45 | 82 $723.33 | 256 $1,494.70 |

| rule | mon | tue6h | total | selected route-days | days positive |
|---|---|---|---|---|---|
| prev_day | $3,444.05 (319) | $1,857.30 (505) | $5,301.35 | 824 | 2 of 2 |
| cumulative | $3,444.05 (319) | $2,136.44 (566) | $5,580.50 | 885 | 2 of 2 |
| cumulative2 | $0.00 (0) | $1,412.75 (258) | $1,412.75 | 258 | 1 of 2 |
| top20 | $801.33 (20) | $675.28 (20) | $1,476.61 | 40 | 2 of 2 |

| route | venue | sun | mon | tue6h | pooled closable | traded | positive |
|---|---|---|---|---|---|---|---|
| mexc:QNTUSDT:ethereum | mexc | $53.06 | $246.29 | $69.14 | $368.49 | 3 | 3 |
| bybit:QNTUSDT:ethereum | bybit | $36.89 | $190.91 | $69.69 | $297.49 | 3 | 3 |
| gate:POND_USDT:ethereum | gate | $64.55 | $18.28 | $211.49 | $294.33 | 3 | 3 |
| QNT|triangular|ethereum:uniswap:0x24EE2c6B|QNT-USDT+ETH-US | kucoin | $37.95 | $176.20 | $41.42 | $255.57 | 3 | 3 |
| QNT|two_point|ethereum:uniswap:0xd57467b3|QNT-USDT | kucoin | . | $176.93 | $57.68 | $234.61 | 2 | 2 |
| POND|two_point|ethereum:uniswap:0xd18748B9|POND-USDT | kucoin | $44.62 | $11.12 | $178.13 | $233.86 | 3 | 3 |
| gate:QNT_USDT:ethereum | gate | $28.55 | $144.97 | $46.26 | $219.78 | 3 | 3 |
| gate:TEVA_USDT:base | gate | . | $155.57 | $7.54 | $163.11 | 2 | 2 |
| SPK|triangular|ethereum:uniswap:0x39f748f2|SPK-USDT+ETH-US | kucoin | . | $62.17 | $78.98 | $141.15 | 2 | 2 |
| mexc:FETUSDT:ethereum | mexc | $109.18 | $2.71 | $1.77 | $113.65 | 3 | 3 |
| QI|triangular|avalanche:traderjoe:0x27745168|QI-USDT+AVAX- | kucoin | $63.18 | $33.67 | $10.39 | $107.24 | 3 | 3 |
| mexc:PONDUSDT:ethereum | mexc | $23.54 | $2.41 | $80.27 | $106.21 | 3 | 3 |
| bingx:AUDIO-USDT:ethereum | bingx | $97.91 | $6.62 | $0.83 | $105.36 | 3 | 3 |
| bingx:QNT-USDT:ethereum | bingx | $16.57 | $82.05 | $6.68 | $105.30 | 3 | 3 |
| QI|triangular|avalanche:pangolin:0xE530dC20|QI-USDT+AVAX-U | kucoin | $60.01 | $29.98 | $10.37 | $100.37 | 3 | 3 |
| mexc:WKCUSDT:bsc | mexc | x | $61.09 | $38.56 | $99.65 | 2 | 2 |
| bybit:AURORAUSDT:ethereum | bybit | $34.11 | $39.34 | $24.04 | $97.50 | 3 | 3 |
| mexc:NOCKUSDT:base | mexc | $56.32 | $34.88 | $4.63 | $95.83 | 3 | 3 |
| htx:btwusdt:bsc | htx | $5.17 | $76.26 | $3.62 | $85.05 | 3 | 3 |
| bybit:APEXUSDT:ethereum | bybit | $5.22 | $73.28 | $5.64 | $84.14 | 3 | 3 |
| mexc:PHAUSDT:ethereum | mexc | $24.60 | $34.52 | $20.89 | $80.00 | 3 | 3 |
| mexc:AURORAUSDT:ethereum | mexc | $23.86 | $32.13 | $23.73 | $79.72 | 3 | 3 |
| gate:AURORA_USDT:ethereum | gate | $25.29 | $30.56 | $21.54 | $77.40 | 3 | 3 |
| mexc:APEXUSDT:ethereum | mexc | $3.97 | $71.08 | $2.16 | $77.22 | 3 | 3 |
| htx:gainusdt:bsc | htx | $3.17 | $20.28 | $46.99 | $70.44 | 3 | 3 |
| AIXBT|triangular|base:uniswap:0x7464850C|AIXBT-USDT+VIRTUA | kucoin | $18.51 | $38.62 | $10.25 | $67.38 | 3 | 3 |
| gate:Q_USDT:bsc | gate | $49.94 | $14.83 | $0.81 | $65.58 | 3 | 3 |
| bybit:ZIGUSDT:ethereum | bybit | $29.04 | $34.49 | $2.05 | $65.58 | 3 | 3 |
| gate:AUDIO_USDT:ethereum | gate | $55.06 | $6.56 | $0.85 | $62.46 | 3 | 3 |
| kucoin:RWA-USDT:base | kucoin | $53.78 | $5.68 | $2.48 | $61.94 | 3 | 3 |
| okx:PHA-USDT:ethereum | okx | $19.94 | $26.93 | $14.82 | $61.69 | 3 | 3 |
| bingx:APEX-USDT:ethereum | bingx | $4.89 | $54.64 | $0.42 | $59.95 | 3 | 3 |
| TEL|triangular|ethereum:uniswap:0xf359492d|TEL-USDT+ETH-US | kucoin | $4.15 | $52.16 | $1.79 | $58.10 | 3 | 3 |
| mexc:ZIGUSDT:ethereum | mexc | $18.25 | $37.27 | $1.11 | $56.63 | 3 | 3 |
| mexc:OLASUSDT:ethereum | mexc | $16.72 | $38.27 | $0.47 | $55.46 | 3 | 3 |
| gate:NAORIS_USDT:ethereum | gate | $39.73 | x | $15.52 | $55.25 | 2 | 2 |
| gate:BZZ_USDT:ethereum | gate | . | $52.21 | $0.70 | $52.91 | 2 | 2 |
| mexc:SUEUSDT:bsc | mexc | $11.69 | $39.61 | $1.31 | $52.61 | 3 | 3 |
| mexc:TELUSDT:ethereum | mexc | $4.58 | $47.22 | . | $51.80 | 2 | 2 |
| gate:WKC_USDT:bsc | gate | . | . | $51.47 | $51.47 | 1 | 1 |
| mexc:PALUSDT:bsc | mexc | . | $0.11 | . | $0.11 | 1 | 1 |
| TAG|triangular|bsc:pancakeswap:0xf0750c37|TAG-USDT+BNB-USD | kucoin | $0.11 | . | . | $0.11 | 1 | 1 |
| htx:ctrusdt:base | htx | . | $0.11 | . | $0.11 | 1 | 1 |
| mexc:LAZIOUSDT:bsc | mexc | . | . | $0.11 | $0.11 | 1 | 1 |
| PLAY|two_point|base:pancakeswap:0xf1CaCd7E|PLAY-USDT | kucoin | . | $0.11 | . | $0.11 | 1 | 1 |
| htx:magicusdt:arbitrum | htx | . | x | $0.11 | $0.11 | 1 | 1 |
| mexc:IMOUSDT:base | mexc | . | $0.11 | . | $0.11 | 1 | 1 |
| CAT|triangular|bsc:pancakeswap:0x6DF9aDc1|CAT-USDT+BNB-USD | kucoin | . | $0.11 | . | $0.11 | 1 | 1 |
| htx:carvusdt:base | htx | . | $0.10 | . | $0.10 | 1 | 1 |
| htx:powrusdt:ethereum | htx | . | $0.10 | . | $0.10 | 1 | 1 |

## LOOSE

| recording | all traded routes | not closable | closable | closable, one per book and pool | closable KuCoin | closable other exchanges |
|---|---|---|---|---|---|---|
| sun | 516 -$2,950.48 | 50 -$2,724.05 | 466 -$226.43 | 261 $64.67 | 114 $4.40 | 352 -$230.83 |
| mon | 744 -$7,604.95 | 65 $2,483.75 | 679 -$10,088.70 | 363 -$9,431.38 | 180 -$512.67 | 499 -$9,576.03 |
| tue6h | 586 $1,511.60 | 93 $4,718.94 | 493 -$3,207.33 | 261 -$3,047.94 | 114 -$302.10 | 379 -$2,905.23 |

| rule | mon | tue6h | total | selected route-days | days positive |
|---|---|---|---|---|---|
| prev_day | $444.33 (224) | $273.52 (323) | $717.84 | 547 | 2 of 2 |
| cumulative | $444.33 (224) | $272.98 (339) | $717.30 | 563 | 2 of 2 |
| cumulative2 | $0.00 (0) | $191.84 (218) | $191.84 | 218 | 1 of 2 |
| top20 | $123.58 (20) | $83.29 (20) | $206.86 | 40 | 2 of 2 |

| route | venue | sun | mon | tue6h | pooled closable | traded | positive |
|---|---|---|---|---|---|---|---|
| mexc:FETUSDT:ethereum | mexc | $213.92 | -$3.34 | -$10.54 | $200.04 | 3 | 1 |
| gate:TEVA_USDT:base | gate | . | $141.56 | -$2.85 | $138.72 | 2 | 1 |
| gate:DSYNC_USDT:ethereum | gate | . | -$0.31 | $121.23 | $120.92 | 2 | 1 |
| mexc:WKCUSDT:bsc | mexc | x | $36.30 | $83.13 | $119.43 | 2 | 2 |
| mexc:XENUSDT:ethereum | mexc | $0.03 | $92.55 | . | $92.58 | 2 | 2 |
| bingx:BASECAT-USDT:base | bingx | $71.00 | $9.35 | $0.06 | $80.41 | 3 | 3 |
| kucoin:RWA-USDT:base | kucoin | $67.43 | $4.92 | $2.56 | $74.91 | 3 | 3 |
| mexc:OLASUSDT:ethereum | mexc | $24.08 | $53.29 | -$3.15 | $74.22 | 3 | 2 |
| gate:WKC_USDT:bsc | gate | . | . | $68.63 | $68.63 | 1 | 1 |
| QI|triangular|avalanche:traderjoe:0x27745168|QI-USDT+AVAX- | kucoin | $47.20 | $17.19 | $3.07 | $67.46 | 3 | 3 |
| gate:POND_USDT:ethereum | gate | $7.57 | $4.98 | $54.12 | $66.67 | 3 | 3 |
| QI|triangular|avalanche:pangolin:0xE530dC20|QI-USDT+AVAX-U | kucoin | $39.91 | $19.89 | $2.39 | $62.19 | 3 | 3 |
| gate:BZZ_USDT:ethereum | gate | . | $53.03 | $0.41 | $53.44 | 2 | 2 |
| gate:PEIPEI_USDT:ethereum | gate | . | $50.98 | $2.07 | $53.05 | 2 | 2 |
| gate:APU_USDT:ethereum | gate | . | $53.30 | -$0.40 | $52.89 | 2 | 1 |
| AIXBT|triangular|base:uniswap:0x7464850C|AIXBT-USDT+VIRTUA | kucoin | $11.55 | $29.96 | $8.02 | $49.52 | 3 | 3 |
| gate:XCX_USDT:bsc | gate | $25.29 | $23.33 | $0.70 | $49.31 | 3 | 3 |
| mexc:WILDUSDT:ethereum | mexc | $10.02 | $40.09 | -$0.90 | $49.21 | 3 | 2 |
| mexc:TRACUSDT:ethereum | mexc | . | . | $48.81 | $48.81 | 1 | 1 |
| mexc:GAMESTOPUSDT:ethereum | mexc | . | $47.21 | . | $47.21 | 1 | 1 |
| gate:FLIP_USDT:ethereum | gate | x | $47.02 | x | $47.02 | 1 | 1 |
| mexc:BZZUSDT:ethereum | mexc | . | $44.32 | . | $44.32 | 1 | 1 |
| bingx:AUDIO-USDT:ethereum | bingx | $46.11 | -$0.25 | -$1.87 | $43.98 | 3 | 1 |
| mexc:OVPPUSDT:base | mexc | $16.42 | $20.42 | $3.08 | $39.92 | 3 | 3 |
| mexc:SUEUSDT:bsc | mexc | -$2.92 | $40.19 | $0.64 | $37.90 | 3 | 2 |
| bybit:AGIUSDT:bsc | bybit | $15.02 | $17.22 | $2.72 | $34.95 | 3 | 3 |
| TRAC|triangular|ethereum:uniswap:0xb1914469|TRAC-USDT+ETH- | kucoin | -$0.27 | . | $32.50 | $32.24 | 2 | 1 |
| htx:btwusdt:bsc | htx | -$7.21 | $43.48 | -$4.52 | $31.75 | 3 | 1 |
| ETHFI|triangular|ethereum:uniswap:0x553f5e94|ETHFI-USDT+ET | kucoin | . | -$0.72 | $32.46 | $31.74 | 2 | 1 |
| mexc:RAILUSDT:ethereum | mexc | $6.81 | $24.65 | . | $31.46 | 2 | 2 |
| gate:CREO_USDT:bsc | gate | $0.37 | $0.26 | $30.26 | $30.89 | 3 | 3 |
| FLOKI|triangular|bsc:pancakeswap:0x231d9e71|FLOKI-USDT+BNB | kucoin | $5.34 | $16.04 | $9.50 | $30.88 | 3 | 3 |
| mexc:FLOKIUSDT:bsc | mexc | $3.48 | $14.96 | $11.44 | $29.87 | 3 | 3 |
| bybit:ESEUSDT:bsc | bybit | $28.08 | $0.47 | $0.63 | $29.18 | 3 | 3 |
| mexc:RIZEUSDT:base | mexc | $18.42 | . | $8.75 | $27.17 | 2 | 2 |
| DMTR|triangular|ethereum:uniswap:0xCf3F7d85|DMTR-USDT+ETH- | kucoin | $3.70 | $8.77 | $12.28 | $24.75 | 3 | 3 |
| kucoin:LAPTOP-USDT:base | kucoin | $21.57 | $2.20 | . | $23.77 | 2 | 2 |
| mexc:XCXUSDT:bsc | mexc | $13.26 | $8.89 | x | $22.14 | 2 | 2 |
| mexc:DSYNCUSDT:ethereum | mexc | -$1.67 | -$0.97 | $24.19 | $21.55 | 3 | 1 |
| gate:LAPTOP_USDT:base | gate | $21.01 | . | . | $21.01 | 1 | 1 |
| htx:mocausdt:ethereum | htx | . | . | -$317.12 | -$317.12 | 1 | 0 |
| bybit:QNTUSDT:ethereum | bybit | -$62.96 | -$195.16 | -$75.15 | -$333.27 | 3 | 0 |
| htx:elonusdt:ethereum | htx | . | -$133.16 | -$251.80 | -$384.96 | 2 | 0 |
| mexc:QNTUSDT:ethereum | mexc | -$62.54 | -$247.65 | -$94.02 | -$404.21 | 3 | 0 |
| QNT|triangular|ethereum:uniswap:0x24EE2c6B|QNT-USDT+ETH-US | kucoin | -$72.55 | -$243.95 | -$101.62 | -$418.12 | 3 | 0 |
| htx:elsausdt:base | htx | x | -$590.05 | -$161.36 | -$751.41 | 2 | 0 |
| htx:checkusdt:base | htx | -$35.89 | x | -$978.43 | -$1,014.33 | 2 | 0 |
| htx:audiousdt:ethereum | htx | x | -$1,745.65 | -$104.44 | -$1,850.09 | 2 | 0 |
| htx:boneusdt:ethereum | htx | -$22.47 | -$2,001.19 | x | -$2,023.66 | 2 | 0 |
| htx:gainusdt:bsc | htx | -$189.74 | -$3,879.89 | -$700.78 | -$4,770.40 | 3 | 0 |

## X_cex_first

| recording | all traded routes | not closable | closable | closable, one per book and pool | closable KuCoin | closable other exchanges |
|---|---|---|---|---|---|---|
| sun | 401 -$24.99 | 43 $1,099.17 | 358 -$1,124.16 | 203 -$259.69 | 88 -$247.46 | 270 -$876.70 |
| mon | 608 -$151.61 | 57 $1,447.92 | 551 -$1,599.53 | 300 -$198.04 | 140 -$585.41 | 411 -$1,014.12 |
| tue6h | 456 -$157.55 | 81 $734.28 | 375 -$891.83 | 208 -$127.83 | 89 -$234.30 | 286 -$657.53 |

| rule | mon | tue6h | total | selected route-days | days positive |
|---|---|---|---|---|---|
| prev_day | $346.18 (165) | $107.31 (276) | $453.49 | 441 | 2 of 2 |
| cumulative | $346.18 (165) | $240.37 (287) | $586.55 | 452 | 2 of 2 |
| cumulative2 | $0.00 (0) | $132.47 (122) | $132.47 | 122 | 1 of 2 |
| top20 | $178.03 (20) | $61.81 (20) | $239.84 | 40 | 2 of 2 |

| route | venue | sun | mon | tue6h | pooled closable | traded | positive |
|---|---|---|---|---|---|---|---|
| mexc:FETUSDT:ethereum | mexc | $101.77 | -$1.96 | -$0.44 | $99.37 | 3 | 1 |
| mexc:WKCUSDT:bsc | mexc | x | $55.43 | $31.93 | $87.36 | 2 | 2 |
| AIXBT|triangular|base:uniswap:0x7464850C|AIXBT-USDT+VIRTUA | kucoin | $16.68 | $38.10 | $10.78 | $65.55 | 3 | 3 |
| htx:btwusdt:bsc | htx | $5.72 | $58.14 | -$0.21 | $63.65 | 3 | 2 |
| bingx:BASECAT-USDT:base | bingx | $48.73 | $4.49 | $0.10 | $53.32 | 3 | 3 |
| mexc:OLASUSDT:ethereum | mexc | $17.57 | $29.55 | $0.14 | $47.26 | 3 | 3 |
| mexc:SUEUSDT:bsc | mexc | -$0.40 | $44.25 | $1.53 | $45.38 | 3 | 2 |
| mexc:NOCKUSDT:base | mexc | $43.19 | -$6.75 | $3.97 | $40.41 | 3 | 2 |
| mexc:OVPPUSDT:base | mexc | $15.82 | $20.25 | $4.12 | $40.19 | 3 | 3 |
| htx:gainusdt:bsc | htx | $1.82 | $15.88 | $22.06 | $39.76 | 3 | 3 |
| htx:boneusdt:ethereum | htx | $9.41 | $29.76 | x | $39.16 | 2 | 2 |
| COQ|triangular|avalanche:traderjoe:0x41aB86EE|COQ-USDT+AVA | kucoin | $8.05 | $15.64 | $14.14 | $37.83 | 3 | 3 |
| gate:PEIPEI_USDT:ethereum | gate | . | $29.59 | $4.82 | $34.41 | 2 | 2 |
| mexc:RAILUSDT:ethereum | mexc | $8.39 | $25.42 | . | $33.81 | 2 | 2 |
| gate:WKC_USDT:bsc | gate | . | . | $27.68 | $27.68 | 1 | 1 |
| QI|triangular|avalanche:pangolin:0xE530dC20|QI-USDT+AVAX-U | kucoin | $23.54 | $9.58 | -$6.92 | $26.21 | 3 | 2 |
| mexc:XENUSDT:ethereum | mexc | $0.39 | $25.79 | . | $26.18 | 2 | 2 |
| mexc:GAMESTOPUSDT:ethereum | mexc | . | $26.04 | . | $26.04 | 1 | 1 |
| mexc:CREPE1USDT:bsc | mexc | $21.41 | $1.61 | $1.00 | $24.01 | 3 | 3 |
| QI|triangular|avalanche:traderjoe:0x27745168|QI-USDT+AVAX- | kucoin | $17.99 | $3.08 | $1.76 | $22.83 | 3 | 3 |
| mexc:QUIDUSDT:base | mexc | $5.14 | $14.25 | $2.56 | $21.95 | 3 | 3 |
| kucoin:DSYNC-USDT:ethereum | kucoin | $1.01 | $2.33 | $16.89 | $20.23 | 3 | 3 |
| mexc:NPCUSDT:ethereum | mexc | $2.72 | $12.91 | $3.05 | $18.68 | 3 | 3 |
| htx:propyusdt:ethereum | htx | . | $14.85 | $3.45 | $18.30 | 2 | 2 |
| kucoin:LAPTOP-USDT:base | kucoin | $16.79 | $0.94 | . | $17.73 | 2 | 2 |
| gate:ACN1_USDT:ethereum | gate | $2.34 | $10.60 | $4.11 | $17.06 | 3 | 3 |
| PAAL|triangular|ethereum:uniswap:0x2a6c340b|PAAL-USDT+ETH- | kucoin | $5.18 | $4.85 | $7.02 | $17.04 | 3 | 3 |
| mexc:TATSUUSDT:ethereum | mexc | $11.37 | $5.33 | . | $16.70 | 2 | 2 |
| htx:elsausdt:base | htx | x | $13.86 | $2.13 | $15.99 | 2 | 2 |
| bybit:AVAILUSDT:ethereum | bybit | $15.44 | $0.51 | x | $15.95 | 2 | 2 |
| mexc:TORNUSDT:ethereum | mexc | x | $13.42 | $2.22 | $15.64 | 2 | 2 |
| htx:audiousdt:ethereum | htx | x | $13.37 | $2.02 | $15.39 | 2 | 2 |
| gate:APU_USDT:ethereum | gate | . | $15.39 | . | $15.39 | 1 | 1 |
| mexc:HARRYUSDT:ethereum | mexc | $1.28 | $13.61 | x | $14.89 | 2 | 2 |
| gate:PAAL_USDT:ethereum | gate | $2.08 | $8.36 | $4.18 | $14.62 | 3 | 3 |
| ETHFI|triangular|ethereum:uniswap:0x553f5e94|ETHFI-USDT+ET | kucoin | . | $2.70 | $11.05 | $13.76 | 2 | 2 |
| mexc:PAALUSDT:ethereum | mexc | $5.56 | $3.59 | $3.92 | $13.07 | 3 | 3 |
| mexc:DSYNCUSDT:ethereum | mexc | $0.97 | $2.15 | $9.21 | $12.32 | 3 | 3 |
| kucoin:LINGO-USDT:base | kucoin | $6.01 | $6.05 | x | $12.06 | 2 | 2 |
| mexc:RIZEUSDT:base | mexc | $4.27 | . | $7.64 | $11.90 | 2 | 2 |
| bingx:AUDIO-USDT:ethereum | bingx | -$158.91 | $4.95 | -$4.09 | -$158.05 | 3 | 1 |
| QNT|two_point|ethereum:uniswap:0xd57467b3|QNT-USDT | kucoin | . | -$118.55 | -$42.66 | -$161.21 | 2 | 0 |
| gate:TEVA_USDT:base | gate | . | -$155.44 | -$10.72 | -$166.16 | 2 | 0 |
| Q|two_point|bsc:pancakeswap:0x8Bafe0bd|Q-USDT | kucoin | -$156.78 | . | -$10.13 | -$166.91 | 2 | 0 |
| gate:POND_USDT:ethereum | gate | -$31.63 | -$9.91 | -$132.10 | -$173.64 | 3 | 0 |
| mexc:QNTUSDT:ethereum | mexc | -$26.97 | -$112.12 | -$35.27 | -$174.36 | 3 | 0 |
| QNT|triangular|ethereum:uniswap:0x24EE2c6B|QNT-USDT+ETH-US | kucoin | -$31.46 | -$139.39 | -$45.48 | -$216.33 | 3 | 0 |
| bybit:QNTUSDT:ethereum | bybit | -$30.33 | -$152.27 | -$40.27 | -$222.87 | 3 | 0 |
| mexc:PONDUSDT:ethereum | mexc | -$62.88 | -$10.19 | -$187.94 | -$261.02 | 3 | 0 |
| gate:QNT_USDT:ethereum | gate | -$29.75 | -$184.41 | -$63.77 | -$277.93 | 3 | 0 |

## cadence_6

| recording | all traded routes | not closable | closable | closable, one per book and pool | closable KuCoin | closable other exchanges |
|---|---|---|---|---|---|---|
| sun | 362 $908.67 | 43 $298.33 | 319 $610.34 | 186 $519.76 | 74 $159.31 | 245 $451.03 |
| mon | 562 $1,260.68 | 57 $1,061.85 | 505 $198.83 | 276 $109.68 | 123 $150.81 | 382 $48.02 |
| tue6h | 418 $595.47 | 80 $462.57 | 338 $132.90 | 187 -$23.37 | 82 $124.54 | 256 $8.36 |

| rule | mon | tue6h | total | selected route-days | days positive |
|---|---|---|---|---|---|
| prev_day | $507.14 (176) | $328.41 (328) | $835.54 | 504 | 2 of 2 |
| cumulative | $507.14 (176) | $337.03 (351) | $844.17 | 527 | 2 of 2 |
| cumulative2 | $0.00 (0) | $223.26 (176) | $223.26 | 176 | 1 of 2 |
| top20 | $197.49 (20) | $86.06 (20) | $283.55 | 40 | 2 of 2 |

| route | venue | sun | mon | tue6h | pooled closable | traded | positive |
|---|---|---|---|---|---|---|---|
| mexc:FETUSDT:ethereum | mexc | $103.93 | -$3.21 | $1.08 | $101.80 | 3 | 2 |
| gate:TEVA_USDT:base | gate | . | $77.30 | $1.02 | $78.32 | 2 | 2 |
| mexc:WKCUSDT:bsc | mexc | x | $38.11 | $38.21 | $76.32 | 2 | 2 |
| gate:POND_USDT:ethereum | gate | $22.33 | $11.72 | $35.34 | $69.39 | 3 | 3 |
| POND|two_point|ethereum:uniswap:0xd18748B9|POND-USDT | kucoin | $17.24 | $12.23 | $34.96 | $64.44 | 3 | 3 |
| AIXBT|triangular|base:uniswap:0x7464850C|AIXBT-USDT+VIRTUA | kucoin | $16.30 | $38.10 | $9.65 | $64.05 | 3 | 3 |
| mexc:NOCKUSDT:base | mexc | $57.64 | $4.65 | $1.47 | $63.75 | 3 | 3 |
| bingx:BASECAT-USDT:base | bingx | $39.83 | $8.09 | $0.10 | $48.02 | 3 | 3 |
| kucoin:RWA-USDT:base | kucoin | $40.08 | $3.79 | $1.98 | $45.85 | 3 | 3 |
| mexc:OLASUSDT:ethereum | mexc | $10.90 | $32.53 | -$1.39 | $42.04 | 3 | 2 |
| QI|triangular|avalanche:traderjoe:0x27745168|QI-USDT+AVAX- | kucoin | $22.10 | $16.36 | $2.72 | $41.18 | 3 | 3 |
| mexc:BZZUSDT:ethereum | mexc | . | $38.83 | . | $38.83 | 1 | 1 |
| mexc:OVPPUSDT:base | mexc | $16.22 | $17.16 | $2.99 | $36.37 | 3 | 3 |
| bybit:AGIUSDT:bsc | bybit | $16.67 | $18.07 | $0.53 | $35.27 | 3 | 3 |
| mexc:SUEUSDT:bsc | mexc | $3.09 | $30.54 | $1.05 | $34.67 | 3 | 3 |
| gate:APU_USDT:ethereum | gate | . | $33.92 | . | $33.92 | 1 | 1 |
| bingx:AUDIO-USDT:ethereum | bingx | $28.70 | $4.83 | -$0.12 | $33.41 | 3 | 2 |
| gate:DSYNC_USDT:ethereum | gate | . | $0.40 | $32.99 | $33.39 | 2 | 2 |
| QI|triangular|avalanche:pangolin:0xE530dC20|QI-USDT+AVAX-U | kucoin | $18.65 | $13.51 | $0.95 | $33.11 | 3 | 3 |
| gate:WKC_USDT:bsc | gate | . | . | $32.58 | $32.58 | 1 | 1 |
| gate:XCX_USDT:bsc | gate | $16.20 | $13.74 | $0.35 | $30.29 | 3 | 3 |
| mexc:XENUSDT:ethereum | mexc | $0.11 | $29.42 | . | $29.52 | 2 | 2 |
| mexc:GAMESTOPUSDT:ethereum | mexc | . | $28.90 | . | $28.90 | 1 | 1 |
| htx:btwusdt:bsc | htx | $0.20 | $27.93 | $0.06 | $28.19 | 3 | 3 |
| gate:BZZ_USDT:ethereum | gate | . | $27.02 | -$0.19 | $26.83 | 2 | 1 |
| mexc:RAILUSDT:ethereum | mexc | $1.42 | $24.58 | . | $26.00 | 2 | 2 |
| gate:FLIP_USDT:ethereum | gate | x | $24.42 | x | $24.42 | 1 | 1 |
| gate:PEIPEI_USDT:ethereum | gate | . | $25.55 | -$3.68 | $21.87 | 2 | 1 |
| bybit:FLOCKUSDT:base | bybit | . | $20.52 | . | $20.52 | 1 | 1 |
| mexc:CREPE1USDT:bsc | mexc | $19.03 | $0.65 | $0.35 | $20.03 | 3 | 3 |
| kucoin:DSYNC-USDT:ethereum | kucoin | $1.03 | -$1.60 | $18.95 | $18.38 | 3 | 2 |
| mexc:HARRYUSDT:ethereum | mexc | -$0.29 | $18.60 | x | $18.31 | 2 | 1 |
| COQ|triangular|avalanche:traderjoe:0x41aB86EE|COQ-USDT+AVA | kucoin | $3.91 | $3.06 | $10.60 | $17.57 | 3 | 3 |
| bybit:AVAILUSDT:ethereum | bybit | $16.85 | $0.61 | x | $17.46 | 2 | 2 |
| mexc:QUIDUSDT:base | mexc | $5.20 | $10.19 | $2.01 | $17.40 | 3 | 3 |
| mexc:DSYNCUSDT:ethereum | mexc | $0.43 | $0.30 | $15.68 | $16.40 | 3 | 3 |
| mexc:TATSUUSDT:ethereum | mexc | $12.19 | $3.85 | . | $16.03 | 2 | 2 |
| mexc:WILDUSDT:ethereum | mexc | $6.54 | $8.93 | -$0.02 | $15.45 | 3 | 2 |
| mexc:RIZEUSDT:base | mexc | $17.00 | . | -$2.23 | $14.77 | 2 | 1 |
| PAAL|triangular|ethereum:uniswap:0x2a6c340b|PAAL-USDT+ETH- | kucoin | $0.20 | $6.48 | $7.84 | $14.52 | 3 | 3 |
| QNT|two_point|ethereum:uniswap:0xd57467b3|QNT-USDT | kucoin | . | -$22.96 | -$2.81 | -$25.77 | 2 | 0 |
| bingx:HIGH-USDT:ethereum | bingx | . | -$27.13 | . | -$27.13 | 1 | 0 |
| bybit:QNTUSDT:ethereum | bybit | -$5.26 | -$25.27 | -$2.11 | -$32.64 | 3 | 0 |
| QNT|triangular|ethereum:uniswap:0x24EE2c6B|QNT-USDT+ETH-US | kucoin | -$5.25 | -$27.37 | -$1.71 | -$34.33 | 3 | 0 |
| htx:audiousdt:ethereum | htx | x | -$40.12 | -$1.42 | -$41.54 | 2 | 0 |
| mexc:QNTUSDT:ethereum | mexc | -$6.14 | -$33.39 | -$3.56 | -$43.08 | 3 | 0 |
| htx:boneusdt:ethereum | htx | $3.52 | -$52.56 | x | -$49.04 | 2 | 1 |
| htx:checkusdt:base | htx | -$0.98 | x | -$107.27 | -$108.25 | 2 | 0 |
| htx:gainusdt:bsc | htx | -$23.95 | -$68.26 | -$79.15 | -$171.37 | 3 | 0 |
| bingx:GTAI-USDT:bsc | bingx | . | -$399.50 | x | -$399.50 | 1 | 0 |

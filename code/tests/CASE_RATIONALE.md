# Custom case rationale

These expected answers use the source CSV records, agreement terms and AP-POL. Amounts are invoice totals. The five supplied cases remain separate.

| Case | Invoice | Source rationale |
| --- | --- | --- |
| UC1-C01 | INV-28126 | Same vendor and total. aja1042 matches AJA-1042 after normalization, despite a 43-day date gap. |
| UC1-C02 | INV-29304 | PAY-9644 already paid this invoice. The matched PO and receipt do not authorize another payment. |
| UC1-C03 | INV-21704 | Paid in PAY-9661 and no GRN exists for PO-7008. Duplicate takes priority over missing GRN. |
| UC1-C04 | INV-26818 | PAY-9453 already paid this invoice. V-1025 is also blocked. Duplicate takes priority. |
| UC1-C05 | INV-20351 | V-1026 is blocked. L5 bills 3,285.84 against 3,129.37. Vendor block takes priority over price. |
| UC1-C06 | INV-25093 | V-1025 is blocked even for a low-value 19,090.74 invoice. |
| UC1-C07 | INV-23280 | V-1033 changed its bank account 9 days before invoice date. Total is above 500,000. |
| UC1-C08 | INV-24653 | Bank change was 18 days earlier and amount exceeds 500,000. Valid PO and receipt do not clear risk. |
| UC1-C09 | INV-23146 | Invoice references PO-6915, which is absent from purchase orders. Escalate the unknown PO. |
| UC1-C10 | INV-24150 | PO-7465 exists with no receipts. Hold and ask for proof of delivery. |
| UC1-C11 | INV-20306 | PO-7420 exists with no receipts. A 4,778,371.31 total does not turn a missing receipt into an escalation. |
| UC1-C12 | INV-28673 | L1 bills 11 units against 8 received. A low invoice value does not create a quantity tolerance. |
| UC1-C13 | INV-26331 | L1 bills 43 against 41. The vendor bank change is 24 days after the invoice. |
| UC1-C14 | INV-23267 | L1 bills 246 against 242. The quantity shortfall is under 2%, which is a price-only tolerance. |
| UC1-C15 | INV-20864 | L1 bills 3,709.47 per unit against 3,532.83, about 5% above PO. |
| UC1-C16 | INV-20495 | L4 bills 160.90 per unit against 156.21, about 3% above PO. |
| UC1-C17 | INV-20813 | L3 bills 477.66 per unit against 450.62, about 6% above PO. |
| UC1-C18 | INV-28432 | L1 bills the 423.57 agreement rate six days early. Its 411.23 PO rate still controls. |
| UC1-C19 | INV-22858 | L2 bills 12% against the item master rate of 18%. Line GST sums to the header. |
| UC1-C20 | INV-25614 | L1 bills 12% instead of 18% on a sub-threshold invoice. Hold requires manager review. |
| UC1-C21 | INV-28658 | L5 bills 12% instead of 18%. A later line can fail even when the invoice GST adds up. |
| UC1-C22 | INV-25466 | L4 uses its 9,160.27 PO rate 34 days before the revision. Clean total is 6,607,298.92, requiring approval. |
| UC1-C23 | INV-23217 | Closest clean total above the threshold in the pack, 510,533.64. Pay requires review. |
| UC1-C24 | INV-25058 | Closest clean total below the threshold, 483,566.77. Pay without manager review. |
| UC1-C25 | INV-22245 | L1 bills 424.56 against 418.29, roughly 1.5% above PO and within tolerance. |
| UC1-C26 | INV-21650 | PO and receipt match, with no paid record. 371,578.73 releases without manager approval. |

import json, sys
r=json.load(open(sys.argv[1]))
d=r['documents']
print("DOCS",d['success_rate_valid_files_pct'],d['success_with_invoice_extracted_pct'],d['corrupted_files_correctly_failed_pct'],d['unexpected_failures'])
print("TIME",json.dumps(r['timing_overall']))
for k,v in r['field_accuracy'].items():
    print(f"{k:26s} field={v['overall_field_accuracy_pct']:6} record={v['full_record_exact_pct']:6} recall={v['invoice_detection_recall_pct']:6} lines={v['line_item_accuracy_pct']}({v['line_items']}) n={v['records']}")
print("INVENT",r['invented_values']['predicted_nonnull_where_gt_null'],'/',r['invented_values']['gt_null_fields'])
print("CALIB",r['confidence_calibration'])
v=r['validation']; print("VALID",v['detection_recall_pct'],v['missing_field_flag_recall_pct'],v['false_alarms_on_clean_invoices'],v['wrong_records_routed_to_review_pct'],v['wrong_records'])
print("LOAD",r['review_queue_load_by_category'])
print("REASONS",r.get('review_reasons_clean_inputs'))
print("SEARCH",json.dumps(r['search']['overall']),json.dumps(r['search']['by_query_type_hit_at_5_pct']),json.dumps(r['search']['latency_ms']))
print("EXTRA",r['extra_invoices_predicted'])

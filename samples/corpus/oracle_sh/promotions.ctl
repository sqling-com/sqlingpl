OPTIONS (SKIP=1)
LOAD DATA
INFILE 'promotions.csv'
APPEND
INTO TABLE promotions
FIELDS TERMINATED BY ',' OPTIONALLY ENCLOSED BY '"'
TRAILING NULLCOLS
(promo_id,
 promo_name,
 promo_subcategory,
 promo_subcategory_id,
 promo_category,
 promo_category_id,
 promo_cost,
 promo_begin_date DATE "YYYY-MM-DD",
 promo_end_date   DATE "YYYY-MM-DD",
 promo_total,
 promo_total_id)

OPTIONS (SKIP=1)
LOAD DATA
INFILE 'supplementary_demographics.csv'
APPEND
INTO TABLE supplementary_demographics
FIELDS TERMINATED BY ',' OPTIONALLY ENCLOSED BY '"'
TRAILING NULLCOLS
(cust_id,
 education,
 occupation,
 household_size,
 yrs_residence,
 affinity_card,
 cricket,
 baseball,
 tennis,
 soccer,
 golf,
 unknown,
 misc,
 comments)

-- Unify categories across articles, indian_media_articles, and x_posts to exact 7+2 taxonomy
-- and protect manual editorial overrides from automated scraper overwrites.

ALTER TABLE IF EXISTS articles ADD COLUMN IF NOT EXISTS manual_category_locked BOOLEAN DEFAULT FALSE;
ALTER TABLE IF EXISTS indian_media_articles ADD COLUMN IF NOT EXISTS manual_category_locked BOOLEAN DEFAULT FALSE;
ALTER TABLE IF EXISTS x_posts ADD COLUMN IF NOT EXISTS manual_category_locked BOOLEAN DEFAULT FALSE;

-- Normalize articles.primary_section
UPDATE articles SET primary_section = CASE primary_section
    WHEN 'India Section' THEN 'India in Nepal'
    WHEN 'China Section' THEN 'China in Nepal'
    WHEN 'Bangladesh Section' THEN 'Bangladesh in Nepal'
    WHEN 'Pakistan Section' THEN 'Pakistan in Nepal'
    WHEN 'Nepal – Internal' THEN 'Nepal Internal'
    WHEN 'Nepal – Internal Politics' THEN 'Nepal Internal'
    WHEN 'Nepal – External' THEN 'Nepal-External'
    WHEN 'Nepal – External Relations (Others)' THEN 'Nepal-External'
    WHEN 'Nepal – Economy' THEN 'Economy'
    WHEN 'Nepal – Others' THEN 'Uncategorized'
    WHEN 'Others' THEN 'Uncategorized'
    WHEN 'General' THEN 'Uncategorized'
    ELSE primary_section
END
WHERE primary_section IN (
    'India Section', 'China Section', 'Bangladesh Section', 'Pakistan Section',
    'Nepal – Internal', 'Nepal – Internal Politics',
    'Nepal – External', 'Nepal – External Relations (Others)',
    'Nepal – Economy', 'Nepal – Others', 'Others', 'General'
);

-- Normalize articles.sections JSON arrays
UPDATE articles
SET sections = REPLACE(
    REPLACE(
        REPLACE(
            REPLACE(
                REPLACE(
                    REPLACE(
                        REPLACE(
                            REPLACE(sections, 'India Section', 'India in Nepal'),
                            'China Section', 'China in Nepal'
                        ),
                        'Bangladesh Section', 'Bangladesh in Nepal'
                    ),
                    'Pakistan Section', 'Pakistan in Nepal'
                ),
                'Nepal – Internal', 'Nepal Internal'
            ),
            'Nepal – External', 'Nepal-External'
        ),
        'Nepal – Economy', 'Economy'
    ),
    'Nepal – Others', 'Uncategorized'
)
WHERE sections IS NOT NULL
  AND (
    sections LIKE '%Section%' OR sections LIKE '%Nepal –%'
  );

-- Normalize indian_media_articles.primary_section
UPDATE indian_media_articles SET primary_section = CASE primary_section
    WHEN 'India Section' THEN 'India in Nepal'
    WHEN 'China Section' THEN 'China in Nepal'
    WHEN 'Bangladesh Section' THEN 'Bangladesh in Nepal'
    WHEN 'Pakistan Section' THEN 'Pakistan in Nepal'
    WHEN 'Nepal – Internal' THEN 'Nepal Internal'
    WHEN 'Nepal – Internal Politics' THEN 'Nepal Internal'
    WHEN 'Nepal – External' THEN 'Nepal-External'
    WHEN 'Nepal – External Relations (Others)' THEN 'Nepal-External'
    WHEN 'Nepal – Economy' THEN 'Economy'
    WHEN 'Nepal – Others' THEN 'Uncategorized'
    WHEN 'Others' THEN 'Uncategorized'
    WHEN 'General' THEN 'Uncategorized'
    ELSE primary_section
END
WHERE primary_section IN (
    'India Section', 'China Section', 'Bangladesh Section', 'Pakistan Section',
    'Nepal – Internal', 'Nepal – Internal Politics',
    'Nepal – External', 'Nepal – External Relations (Others)',
    'Nepal – Economy', 'Nepal – Others', 'Others', 'General'
);

UPDATE indian_media_articles
SET sections = REPLACE(
    REPLACE(
        REPLACE(
            REPLACE(
                REPLACE(
                    REPLACE(
                        REPLACE(
                            REPLACE(sections, 'India Section', 'India in Nepal'),
                            'China Section', 'China in Nepal'
                        ),
                        'Bangladesh Section', 'Bangladesh in Nepal'
                    ),
                    'Pakistan Section', 'Pakistan in Nepal'
                ),
                'Nepal – Internal', 'Nepal Internal'
            ),
            'Nepal – External', 'Nepal-External'
        ),
        'Nepal – Economy', 'Economy'
    ),
    'Nepal – Others', 'Uncategorized'
)
WHERE sections IS NOT NULL
  AND (
    sections LIKE '%Section%' OR sections LIKE '%Nepal –%'
  );

-- Normalize x_posts.structured_category
UPDATE x_posts SET structured_category = CASE structured_category
    WHEN 'India Section' THEN 'India in Nepal'
    WHEN 'China Section' THEN 'China in Nepal'
    WHEN 'Bangladesh Section' THEN 'Bangladesh in Nepal'
    WHEN 'Pakistan Section' THEN 'Pakistan in Nepal'
    WHEN 'Nepal – Internal' THEN 'Nepal Internal'
    WHEN 'Nepal – Internal Politics' THEN 'Nepal Internal'
    WHEN 'Nepal – External' THEN 'Nepal-External'
    WHEN 'Nepal – External Relations (Others)' THEN 'Nepal-External'
    WHEN 'Nepal – Economy' THEN 'Economy'
    WHEN 'Nepal – Others' THEN 'Uncategorized'
    WHEN 'Others' THEN 'Uncategorized'
    WHEN 'General' THEN 'Uncategorized'
    ELSE structured_category
END
WHERE structured_category IN (
    'India Section', 'China Section', 'Bangladesh Section', 'Pakistan Section',
    'Nepal – Internal', 'Nepal – Internal Politics',
    'Nepal – External', 'Nepal – External Relations (Others)',
    'Nepal – Economy', 'Nepal – Others', 'Others', 'General'
);

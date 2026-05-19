ALTER TABLE `persons`
    ADD COLUMN `name_ko` VARCHAR(100) NULL COMMENT '한글 이름' AFTER `name`,
    ADD COLUMN `name_en` VARCHAR(100) NULL COMMENT '영문 이름' AFTER `name_ko`;

UPDATE `persons`
SET `name_ko` = `name`
WHERE `name_ko` IS NULL;

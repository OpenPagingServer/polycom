CREATE TABLE IF NOT EXISTS `endpoints-output-polycom-push` (
  `ipv4` VARCHAR(255) CHARACTER SET ascii COLLATE ascii_general_ci NOT NULL,
  `status` ENUM('New', 'Unchecked', 'Offline', 'Online') NOT NULL DEFAULT 'Unchecked',
  `username` VARCHAR(255) NOT NULL DEFAULT '',
  `password` VARCHAR(255) NOT NULL DEFAULT '',
  PRIMARY KEY (`ipv4`),
  KEY `status_idx` (`status`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_general_ci;

CREATE TABLE IF NOT EXISTS `endpoints-output-polycom-ptt` (
  `id` INT NOT NULL AUTO_INCREMENT,
  `name` VARCHAR(100) NOT NULL DEFAULT '',
  `ip` VARCHAR(45) NOT NULL DEFAULT '',
  `port` INT NOT NULL DEFAULT 0,
  `group` INT NOT NULL DEFAULT 1,
  `codec` ENUM('G.711Mu', 'G.726QI', 'G.722') NOT NULL DEFAULT 'G.722',
  PRIMARY KEY (`id`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_general_ci;

CREATE TABLE IF NOT EXISTS `endpoints-output-polycom-paging` (
  `id` INT NOT NULL AUTO_INCREMENT,
  `name` VARCHAR(100) NOT NULL DEFAULT '',
  `ip` VARCHAR(45) NOT NULL DEFAULT '',
  `port` INT NOT NULL DEFAULT 0,
  `group` INT NOT NULL DEFAULT 1,
  `codec` ENUM('G.711Mu', 'G.726QI', 'G.722') NOT NULL DEFAULT 'G.722',
  PRIMARY KEY (`id`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_general_ci;
CREATE TABLE IF NOT EXISTS `endpoints-modulesettings-polycom` (
  `parameter` VARCHAR(64) NOT NULL,
  `value` VARCHAR(255) NOT NULL DEFAULT '',
  PRIMARY KEY (`parameter`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_general_ci;

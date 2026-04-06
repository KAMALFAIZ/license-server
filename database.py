"""Database layer pour le serveur de licences"""
import pyodbc
import logging
from config import get_settings

logger = logging.getLogger(__name__)


def get_connection():
    settings = get_settings()
    conn_str = (
        f"DRIVER={settings.DB_DRIVER};"
        f"SERVER={settings.DB_SERVER};"
        f"DATABASE={settings.DB_NAME};"
        f"UID={settings.DB_USER};"
        f"PWD={settings.DB_PASSWORD};"
        f"TrustServerCertificate=yes"
    )
    return pyodbc.connect(conn_str)


def init_database():
    """Cree les tables du serveur de licences si elles n'existent pas"""
    settings = get_settings()

    # D'abord se connecter au master pour creer la DB si necessaire
    try:
        conn_str = (
            f"DRIVER={settings.DB_DRIVER};"
            f"SERVER={settings.DB_SERVER};"
            f"DATABASE=master;"
            f"UID={settings.DB_USER};"
            f"PWD={settings.DB_PASSWORD};"
            f"TrustServerCertificate=yes"
        )
        conn = pyodbc.connect(conn_str, autocommit=True)
        cursor = conn.cursor()
        cursor.execute(f"""
            IF NOT EXISTS (SELECT name FROM sys.databases WHERE name = '{settings.DB_NAME}')
            CREATE DATABASE [{settings.DB_NAME}]
        """)
        conn.close()
        logger.info(f"[DB] Database {settings.DB_NAME} ready")
    except Exception as e:
        logger.error(f"[DB] Error creating database: {e}")

    # Creer les tables
    conn = get_connection()
    conn.autocommit = True
    cursor = conn.cursor()

    # Table des clients
    cursor.execute("""
        IF NOT EXISTS (SELECT * FROM sysobjects WHERE name='LIC_Clients' AND xtype='U')
        CREATE TABLE LIC_Clients (
            id INT IDENTITY(1,1) PRIMARY KEY,
            code VARCHAR(50) UNIQUE NOT NULL,
            name NVARCHAR(200) NOT NULL,
            email NVARCHAR(200),
            phone NVARCHAR(50),
            address NVARCHAR(500),
            contact_name NVARCHAR(200),
            notes NVARCHAR(MAX),
            actif BIT DEFAULT 1,
            date_creation DATETIME DEFAULT GETDATE()
        )
    """)

    # Table des licences
    cursor.execute("""
        IF NOT EXISTS (SELECT * FROM sysobjects WHERE name='LIC_Licenses' AND xtype='U')
        CREATE TABLE LIC_Licenses (
            id INT IDENTITY(1,1) PRIMARY KEY,
            license_key VARCHAR(2000) UNIQUE NOT NULL,
            client_id INT NOT NULL,
            [plan] VARCHAR(30) DEFAULT 'standard',
            max_users INT DEFAULT 5,
            max_dwh INT DEFAULT 1,
            features NVARCHAR(MAX),
            machine_id VARCHAR(64) NULL,
            expiry_date DATETIME NOT NULL,
            status VARCHAR(20) DEFAULT 'valid',
            activated_at DATETIME NULL,
            last_check DATETIME NULL,
            check_count INT DEFAULT 0,
            hostname NVARCHAR(200) NULL,
            ip_address VARCHAR(50) NULL,
            app_version VARCHAR(20) NULL,
            deployment_mode VARCHAR(20) DEFAULT 'on-premise',
            is_trial BIT DEFAULT 0,
            grace_period_days INT DEFAULT 0,
            max_activations INT DEFAULT 1,
            actif BIT DEFAULT 1,
            date_creation DATETIME DEFAULT GETDATE(),
            date_modification DATETIME DEFAULT GETDATE(),
            CONSTRAINT FK_LIC_Client FOREIGN KEY (client_id) REFERENCES LIC_Clients(id)
        )
    """)

    # Table des logs de validation
    cursor.execute("""
        IF NOT EXISTS (SELECT * FROM sysobjects WHERE name='LIC_Validation_Log' AND xtype='U')
        CREATE TABLE LIC_Validation_Log (
            id BIGINT IDENTITY(1,1) PRIMARY KEY,
            license_id INT NULL,
            action VARCHAR(30) NOT NULL,
            machine_id VARCHAR(64),
            ip_address VARCHAR(50),
            hostname NVARCHAR(200),
            app_version VARCHAR(20),
            status VARCHAR(20),
            message NVARCHAR(MAX),
            date_action DATETIME DEFAULT GETDATE()
        )
    """)

    # Table des activations (pour max_activations et licences flottantes)
    cursor.execute("""
        IF NOT EXISTS (SELECT * FROM sysobjects WHERE name='LIC_Activations' AND xtype='U')
        CREATE TABLE LIC_Activations (
            id INT IDENTITY(1,1) PRIMARY KEY,
            license_id INT NOT NULL,
            machine_id VARCHAR(64) NOT NULL,
            hostname NVARCHAR(200),
            ip_address VARCHAR(50),
            activated_at DATETIME DEFAULT GETDATE(),
            last_seen DATETIME DEFAULT GETDATE(),
            actif BIT DEFAULT 1,
            CONSTRAINT FK_LIC_Act_License FOREIGN KEY (license_id) REFERENCES LIC_Licenses(id)
        )
    """)

    # Table des sessions flottantes (concurrent users)
    cursor.execute("""
        IF NOT EXISTS (SELECT * FROM sysobjects WHERE name='LIC_FloatingSessions' AND xtype='U')
        CREATE TABLE LIC_FloatingSessions (
            id INT IDENTITY(1,1) PRIMARY KEY,
            license_id INT NOT NULL,
            machine_id VARCHAR(64) NOT NULL,
            hostname NVARCHAR(200),
            ip_address VARCHAR(50),
            started_at DATETIME DEFAULT GETDATE(),
            last_heartbeat DATETIME DEFAULT GETDATE(),
            CONSTRAINT FK_LIC_Float_License FOREIGN KEY (license_id) REFERENCES LIC_Licenses(id)
        )
    """)

    # Table des webhooks
    cursor.execute("""
        IF NOT EXISTS (SELECT * FROM sysobjects WHERE name='LIC_Webhooks' AND xtype='U')
        CREATE TABLE LIC_Webhooks (
            id INT IDENTITY(1,1) PRIMARY KEY,
            url NVARCHAR(500) NOT NULL,
            events NVARCHAR(500) NOT NULL,
            secret VARCHAR(100),
            actif BIT DEFAULT 1,
            date_creation DATETIME DEFAULT GETDATE()
        )
    """)

    # Table du journal d'audit admin
    cursor.execute("""
        IF NOT EXISTS (SELECT * FROM sysobjects WHERE name='LIC_AuditLog' AND xtype='U')
        CREATE TABLE LIC_AuditLog (
            id BIGINT IDENTITY(1,1) PRIMARY KEY,
            action VARCHAR(50) NOT NULL,
            entity_type VARCHAR(30),
            entity_id INT,
            details NVARCHAR(MAX),
            ip_address VARCHAR(50),
            date_action DATETIME DEFAULT GETDATE()
        )
    """)

    # Table IP whitelist/blacklist
    cursor.execute("""
        IF NOT EXISTS (SELECT * FROM sysobjects WHERE name='LIC_IPRules' AND xtype='U')
        CREATE TABLE LIC_IPRules (
            id INT IDENTITY(1,1) PRIMARY KEY,
            ip_address VARCHAR(50) NOT NULL,
            rule_type VARCHAR(10) NOT NULL,
            reason NVARCHAR(200),
            actif BIT DEFAULT 1,
            date_creation DATETIME DEFAULT GETDATE()
        )
    """)

    # Migrations: ajouter les nouvelles colonnes si tables existantes
    migrations = [
        ("LIC_Licenses", "deployment_mode", "ALTER TABLE LIC_Licenses ADD deployment_mode VARCHAR(20) DEFAULT 'on-premise'"),
        ("LIC_Licenses", "is_trial",        "ALTER TABLE LIC_Licenses ADD is_trial BIT DEFAULT 0"),
        ("LIC_Licenses", "grace_period_days","ALTER TABLE LIC_Licenses ADD grace_period_days INT DEFAULT 0"),
        ("LIC_Licenses", "max_activations", "ALTER TABLE LIC_Licenses ADD max_activations INT DEFAULT 1"),
    ]
    for table, col, sql in migrations:
        try:
            cursor.execute(f"""
                IF NOT EXISTS (
                    SELECT * FROM sys.columns
                    WHERE object_id = OBJECT_ID('{table}') AND name = '{col}'
                )
                {sql}
            """)
        except Exception as e:
            logger.warning(f"[DB] Migration {table}.{col}: {e}")

    # Index
    cursor.execute("""
        IF NOT EXISTS (SELECT * FROM sys.indexes WHERE name = 'IX_LIC_Licenses_key')
            CREATE INDEX IX_LIC_Licenses_key ON LIC_Licenses(license_key);
        IF NOT EXISTS (SELECT * FROM sys.indexes WHERE name = 'IX_LIC_Licenses_client')
            CREATE INDEX IX_LIC_Licenses_client ON LIC_Licenses(client_id);
        IF NOT EXISTS (SELECT * FROM sys.indexes WHERE name = 'IX_LIC_Licenses_status')
            CREATE INDEX IX_LIC_Licenses_status ON LIC_Licenses(status);
        IF NOT EXISTS (SELECT * FROM sys.indexes WHERE name = 'IX_LIC_Log_date')
            CREATE INDEX IX_LIC_Log_date ON LIC_Validation_Log(date_action);
        IF NOT EXISTS (SELECT * FROM sys.indexes WHERE name = 'IX_LIC_Act_license')
            CREATE INDEX IX_LIC_Act_license ON LIC_Activations(license_id);
        IF NOT EXISTS (SELECT * FROM sys.indexes WHERE name = 'IX_LIC_Float_license')
            CREATE INDEX IX_LIC_Float_license ON LIC_FloatingSessions(license_id);
        IF NOT EXISTS (SELECT * FROM sys.indexes WHERE name = 'IX_LIC_Audit_date')
            CREATE INDEX IX_LIC_Audit_date ON LIC_AuditLog(date_action);
        IF NOT EXISTS (SELECT * FROM sys.indexes WHERE name = 'IX_LIC_IP_addr')
            CREATE INDEX IX_LIC_IP_addr ON LIC_IPRules(ip_address);
    """)

    conn.close()
    logger.info("[DB] License tables initialized")
